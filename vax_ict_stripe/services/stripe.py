"""Stripe connector service (REST API v1 over requests; the SDK is not needed).

Financial safety: a succeeded payment is not a bank payout. Gross, fee, net
and currency are kept apart, and nothing is posted to accounting.

References: https://docs.stripe.com/api and https://docs.stripe.com/webhooks
"""
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone

from odoo import _

from odoo.addons.vax_ict_core.services.base import ConnectorService
from odoo.addons.vax_ict_core.services.errors import AUTHENTICATION, VALIDATION, IctError
from odoo.addons.vax_ict_core.services.registry import register

API = 'https://api.stripe.com/v1'
PAGE_SIZE = 100
MAX_PAGES = 20  # 2,000 objects per run and type
ZERO_DECIMAL = {'BIF', 'CLP', 'DJF', 'GNF', 'JPY', 'KMF', 'KRW', 'MGA', 'PYG', 'RWF', 'UGX', 'VND', 'VUV',
                'XAF', 'XOF', 'XPF'}
THREE_DECIMAL = {'BHD', 'JOD', 'KWD', 'OMR', 'TND'}

PAYMENT_EVENTS = {'payment_intent.succeeded', 'payment_intent.payment_failed', 'payment_intent.canceled',
                  'payment_intent.processing', 'payment_intent.amount_capturable_updated'}
REFUND_EVENTS = {'refund.created', 'refund.updated', 'refund.failed', 'charge.refunded', 'charge.refund.updated'}
DISPUTE_EVENTS = {'charge.dispute.created', 'charge.dispute.updated', 'charge.dispute.closed'}
PAYOUT_EVENTS = {'payout.paid', 'payout.failed', 'payout.canceled'}

# Stripe status → the status vocabulary shared with Odoo payment.transaction
PI_STATUS = {
    'succeeded': 'done', 'requires_capture': 'authorized', 'canceled': 'failed', 'processing': 'pending',
    'requires_payment_method': 'pending', 'requires_confirmation': 'pending', 'requires_action': 'pending',
}
REFUND_STATUS = {'succeeded': 'done', 'pending': 'pending', 'requires_action': 'pending', 'failed': 'failed',
                 'canceled': 'failed'}
ODOO_STATUS = {'draft': 'pending', 'pending': 'pending', 'authorized': 'authorized', 'done': 'done',
               'cancel': 'failed', 'error': 'failed'}


def to_major(amount, currency):
    if amount is None:
        return 0.0
    code = (currency or '').upper()
    if code in ZERO_DECIMAL:
        return float(amount)
    if code in THREE_DECIMAL:
        return amount / 1000.0
    return amount / 100.0


def from_ts(ts):
    if not ts:
        return False
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).replace(tzinfo=None)


def to_ts(dt):
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


@register('stripe')
class StripeService(ConnectorService):
    credential_keys = [
        ('api_key', "Restricted API key", "rk_… key with read access to payments, refunds, disputes, payouts, "
                                          "balance and events"),
        ('webhook_secret', "Webhook signing secret", "whsec_… from the webhook endpoint in Stripe"),
    ]
    sensitive_keys = ('billing_details', 'shipping', 'receipt_email', 'payment_method_details', 'customer_details',
                      'source', 'client_secret', 'last4', 'exp_month', 'exp_year', 'fingerprint')
    handled_event_types = PAYMENT_EVENTS | REFUND_EVENTS | DISPUTE_EVENTS | PAYOUT_EVENTS

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------
    def api(self, method, path, params=None, data=None):
        headers = {'Authorization': 'Bearer %s' % self.credential('api_key')}
        if self.integration.stripe_api_version:
            headers['Stripe-Version'] = self.integration.stripe_api_version
        return self.request(method, API + path, params=params, data=data, headers=headers).json()

    def _check_key_mode(self):
        key = self.credential('api_key')
        is_test = '_test_' in key
        if self.integration.environment == 'live' and is_test:
            raise IctError(_("This live integration uses a Stripe test key."), VALIDATION)
        if self.integration.environment == 'test' and not is_test:
            raise IctError(_("This test integration uses a Stripe live key."), VALIDATION)

    def test_connection(self):
        self._check_key_mode()
        balance = self.api('GET', '/balance')
        parts = ['%s %s' % (to_major(b.get('amount'), b.get('currency')), (b.get('currency') or '').upper())
                 for b in balance.get('available') or []]
        return _("Connected to Stripe (%(mode)s). Available balance: %(bal)s",
                 mode=_("live") if balance.get('livemode') else _("test"), bal=', '.join(parts) or '0')

    def webhook_setup_info(self):
        return _("In Stripe > Developers > Webhooks, add the URL above and select the events: %s. "
                 "Then paste the endpoint's signing secret (whsec_…) in the credentials.",
                 ', '.join(sorted(self.handled_event_types)))

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------
    def verify_webhook(self, headers, raw_body):
        header = headers.get('stripe-signature') or ''
        secret = self.integration._get_credential('webhook_secret')
        if not header or not secret:
            raise IctError("Missing Stripe signature or secret", AUTHENTICATION)
        timestamp, signatures = None, []
        for item in header.split(','):
            key, _sep, value = item.strip().partition('=')
            if key == 't':
                timestamp = value
            elif key == 'v1':
                signatures.append(value)
        if not timestamp or not signatures or not timestamp.isdigit():
            raise IctError("Malformed Stripe-Signature header", AUTHENTICATION)
        signed = timestamp.encode() + b'.' + raw_body
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(expected, s) for s in signatures):
            raise IctError("Invalid Stripe signature", AUTHENTICATION)
        tolerance = self.integration.stripe_signature_tolerance or 300
        if abs(time.time() - int(timestamp)) > tolerance:
            raise IctError("Stripe signature timestamp outside tolerance", AUTHENTICATION)

    def parse_webhook(self, headers, raw_body):
        try:
            event = json.loads(raw_body or b'{}')
        except ValueError as exc:
            raise IctError("Body is not JSON", VALIDATION) from exc
        return self._envelope(event)

    def _envelope(self, event):
        if not event.get('id') or not event.get('type'):
            raise IctError("Not a Stripe event", VALIDATION)
        if bool(event.get('livemode')) != (self.integration.environment == 'live'):
            raise IctError("Event mode does not match the integration environment", VALIDATION)
        obj = (event.get('data') or {}).get('object') or {}
        return {
            'provider_event_id': event['id'],
            'event_type': event['type'],
            'external_id': obj.get('id'),
            'external_reference': obj.get('description') or obj.get('payment_intent') or obj.get('id'),
            'payload': event,
        }

    def fetch_payload(self, transaction):
        event = transaction.event_ids[:1]
        if not event:
            raise IctError(_("No Stripe event is linked to this transaction."), VALIDATION)
        return self.api('GET', '/events/%s' % event.provider_event_id)

    # ------------------------------------------------------------------
    # Processing: always re-read the authoritative object
    # ------------------------------------------------------------------
    def process(self, transaction, payload, replay=False):
        event_type = payload.get('type') or transaction.event_type
        obj = ((payload.get('data') or {}).get('object')) or {}
        if event_type in PAYMENT_EVENTS:
            intent = self.api('GET', '/payment_intents/%s' % obj['id'],
                              params={'expand[]': 'latest_charge.balance_transaction'})
            records = [self._store_payment_intent(intent, event_type)]
        elif event_type in REFUND_EVENTS:
            if obj.get('object') == 'charge':
                refunds = self.api('GET', '/refunds', params={'charge': obj['id'], 'limit': 100,
                                                              'expand[]': 'data.balance_transaction'})
                records = [self._store_refund(r, event_type) for r in refunds.get('data') or []]
            else:
                refund = self.api('GET', '/refunds/%s' % obj['id'], params={'expand[]': 'balance_transaction'})
                records = [self._store_refund(refund, event_type)]
        elif event_type in DISPUTE_EVENTS:
            dispute = self.api('GET', '/disputes/%s' % obj['id'], params={'expand[]': 'balance_transactions'})
            records = [self._store_dispute(dispute, event_type)]
        elif event_type in PAYOUT_EVENTS:
            payout = self.api('GET', '/payouts/%s' % obj['id'], params={'expand[]': 'balance_transaction'})
            records = [self._store_payout(payout, event_type)]
        else:
            return {'message': _("Event type %s is not processed.", event_type)}
        if not records:
            return {'message': _("Nothing to record.")}
        main = records[0]
        target = main.payment_transaction_id or main
        matched = sum(1 for r in records if r.payment_transaction_id)
        message = _("%(n)s Stripe record(s) stored, %(m)s matched to Odoo payments", n=len(records), m=matched)
        return {'odoo_model': target._name, 'odoo_res_id': target.id, 'message': message}

    def _upsert(self, vals):
        Obj = self.env['vax.stripe.object'].sudo()
        record = Obj.search([('integration_id', '=', self.integration.id), ('stripe_id', '=', vals['stripe_id'])],
                            limit=1)
        if record:
            record.write(vals)
            return record
        return Obj.create(dict(vals, integration_id=self.integration.id))

    @staticmethod
    def _balance(bt, currency):
        if not isinstance(bt, dict):
            return {'balance_transaction_id': bt or False}
        cur = bt.get('currency') or currency
        return {
            'balance_transaction_id': bt.get('id'),
            'fee': to_major(bt.get('fee'), cur),
            'net': to_major(bt.get('net'), cur),
            'settlement_currency_code': (cur or '').upper(),
        }

    def _reference(self, obj):
        key = self.integration.stripe_reference_metadata_key
        metadata = obj.get('metadata') or {}
        return (key and metadata.get(key)) or obj.get('description') or False

    def _match_payment(self, provider_reference, reference=None, refund=False):
        Tx = self.env['payment.transaction'].sudo()
        domain = self._odoo_tx_domain()
        tx = Tx.search(domain + [('provider_reference', '=', provider_reference)], limit=1)
        if not tx and reference and not refund:
            tx = Tx.search(domain + [('reference', '=', reference)], limit=1)
        return tx

    def _store_payment_intent(self, intent, event_type):
        currency = intent.get('currency')
        charge = intent.get('latest_charge') if isinstance(intent.get('latest_charge'), dict) else {}
        received = intent.get('amount_received') or 0
        vals = {
            'object_type': 'payment_intent',
            'stripe_id': intent['id'],
            'payment_intent_id': intent['id'],
            'charge_id': charge.get('id') or (intent.get('latest_charge') if isinstance(intent.get('latest_charge'), str) else False),
            'status': intent.get('status'),
            'currency_code': (currency or '').upper(),
            'amount': to_major(received or intent.get('amount'), currency),
            'fee': 0.0, 'net': 0.0,
            'description': (intent.get('description') or '')[:250],
            'reference': self._reference(intent),
            'stripe_created_at': from_ts(intent.get('created')),
            'livemode': bool(intent.get('livemode')),
            'last_event_type': event_type,
        }
        vals.update(self._balance(charge.get('balance_transaction'), currency))
        vals['payment_transaction_id'] = self._match_payment(intent['id'], vals['reference']).id
        return self._upsert(vals)

    def _store_refund(self, refund, event_type):
        currency = refund.get('currency')
        vals = {
            'object_type': 'refund',
            'stripe_id': refund['id'],
            'payment_intent_id': refund.get('payment_intent') if isinstance(refund.get('payment_intent'), str) else False,
            'charge_id': refund.get('charge') if isinstance(refund.get('charge'), str) else False,
            'status': refund.get('status'),
            'currency_code': (currency or '').upper(),
            'amount': to_major(refund.get('amount'), currency),
            'fee': 0.0, 'net': 0.0,
            'description': (refund.get('reason') or '')[:250],
            'reference': (refund.get('metadata') or {}).get(self.integration.stripe_reference_metadata_key or '') or False,
            'stripe_created_at': from_ts(refund.get('created')),
            'last_event_type': event_type,
        }
        vals.update(self._balance(refund.get('balance_transaction'), currency))
        vals['payment_transaction_id'] = self._match_payment(refund['id'], refund=True).id
        return self._upsert(vals)

    def _store_dispute(self, dispute, event_type):
        currency = dispute.get('currency')
        bts = dispute.get('balance_transactions') or []
        vals = {
            'object_type': 'dispute',
            'stripe_id': dispute['id'],
            'payment_intent_id': dispute.get('payment_intent') if isinstance(dispute.get('payment_intent'), str) else False,
            'charge_id': dispute.get('charge') if isinstance(dispute.get('charge'), str) else False,
            'status': dispute.get('status'),
            'currency_code': (currency or '').upper(),
            'amount': to_major(dispute.get('amount'), currency),
            'fee': sum(to_major(bt.get('fee'), bt.get('currency')) for bt in bts if isinstance(bt, dict)),
            'net': sum(to_major(bt.get('net'), bt.get('currency')) for bt in bts if isinstance(bt, dict)),
            'description': (dispute.get('reason') or '')[:250],
            'stripe_created_at': from_ts(dispute.get('created')),
            'livemode': bool(dispute.get('livemode')),
            'last_event_type': event_type,
        }
        if vals['payment_intent_id']:
            vals['payment_transaction_id'] = self._match_payment(vals['payment_intent_id']).id
        return self._upsert(vals)

    def _store_payout(self, payout, event_type):
        currency = payout.get('currency')
        vals = {
            'object_type': 'payout',
            'stripe_id': payout['id'],
            'status': payout.get('status'),
            'currency_code': (currency or '').upper(),
            'amount': to_major(payout.get('amount'), currency),
            'description': (payout.get('description') or '')[:250],
            'stripe_created_at': from_ts(payout.get('created')),
            'arrival_date': from_ts(payout.get('arrival_date')) and from_ts(payout.get('arrival_date')).date(),
            'livemode': bool(payout.get('livemode')),
            'last_event_type': event_type,
        }
        vals.update(self._balance(payout.get('balance_transaction'), currency))
        return self._upsert(vals)

    # ------------------------------------------------------------------
    # Backfill and reconciliation
    # ------------------------------------------------------------------
    def _list(self, path, params):
        """Paginate a Stripe list endpoint; sets ``self.truncated`` when capped."""
        params = dict(params, limit=PAGE_SIZE)
        for _page in range(MAX_PAGES):
            page = self.api('GET', path, params=params)
            data = page.get('data') or []
            yield from data
            if not page.get('has_more') or not data:
                return
            params['starting_after'] = data[-1]['id']
        self.truncated = True

    def backfill(self, date_from, date_to=None):
        self.truncated = False
        params = {'created[gte]': to_ts(date_from), 'types[]': sorted(self.handled_event_types)}
        if date_to:
            params['created[lte]'] = to_ts(date_to)
        return [self._envelope(event) for event in self._list('/events', params)]

    def _odoo_tx_domain(self):
        integration = self.integration
        domain = [('company_id', '=', integration.company_id.id)]
        if integration.stripe_provider_ids:
            domain.append(('provider_id', 'in', integration.stripe_provider_ids.ids))
        else:
            domain.append(('provider_id.code', '=', 'stripe'))
        return domain

    def fetch_external_records(self, date_from, date_to):
        self.truncated = False
        window = {'created[gte]': to_ts(date_from), 'created[lte]': to_ts(date_to)}
        records = []
        for pi in self._list('/payment_intents', window):
            if pi.get('status') in ('requires_payment_method', 'requires_confirmation') and not pi.get('amount_received'):
                continue  # abandoned checkouts never reached Odoo's payment flow
            currency = pi.get('currency')
            records.append({
                'key': pi['id'],
                'secondary_key': self._reference(pi),
                'amount': to_major(pi.get('amount_received') or pi.get('amount'), currency),
                'currency': (currency or '').upper(),
                'status': PI_STATUS.get(pi.get('status'), pi.get('status')),
                'date': from_ts(pi.get('created')),
                'values': {'type': 'payment', 'stripe_status': pi.get('status')},
            })
        for refund in self._list('/refunds', window):
            currency = refund.get('currency')
            records.append({
                'key': refund['id'],
                'amount': to_major(refund.get('amount'), currency),
                'currency': (currency or '').upper(),
                'status': REFUND_STATUS.get(refund.get('status'), refund.get('status')),
                'date': from_ts(refund.get('created')),
                'values': {'type': 'refund', 'stripe_status': refund.get('status')},
            })
        return records

    def fetch_odoo_records(self, date_from, date_to):
        txs = self.env['payment.transaction'].sudo().search(self._odoo_tx_domain() + [
            ('create_date', '>=', date_from), ('create_date', '<=', date_to),
            ('operation', '!=', 'validation'), ('state', '!=', 'draft')])
        return [{
            'key': tx.provider_reference or False,
            'secondary_key': tx.reference,
            'amount': abs(tx.amount),
            'currency': tx.currency_id.name,
            'status': ODOO_STATUS.get(tx.state, tx.state),
            'date': tx.create_date,
            'odoo_model': 'payment.transaction',
            'odoo_res_id': tx.id,
            'name': tx.reference,
            'values': {'type': 'refund' if tx.operation == 'refund' else 'payment', 'odoo_state': tx.state},
        } for tx in txs]
