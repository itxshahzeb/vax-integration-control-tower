import hashlib
import hmac
import json

from lxml import etree
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.vax_ict_core.services.errors import AUTHENTICATION, VALIDATION, IctError
from odoo.addons.vax_ict_core.tests.common import IctCommon, fake_response
from odoo.addons.vax_ict_stripe.services.stripe import to_major

REQUEST = 'odoo.addons.vax_ict_core.services.base.requests.request'
WHSEC = 'whsec_test_123'

INTENT = {
    'id': 'pi_1', 'object': 'payment_intent', 'amount': 5000, 'amount_received': 5000, 'currency': 'usd',
    'status': 'succeeded', 'description': 'S00042-1', 'metadata': {}, 'created': 1765450000, 'livemode': False,
    'latest_charge': {'id': 'ch_1', 'balance_transaction': {'id': 'txn_1', 'fee': 175, 'net': 4825,
                                                            'currency': 'usd'}},
    'receipt_email': 'buyer@example.com',
}
REFUND = {'id': 're_1', 'object': 'refund', 'amount': 1000, 'currency': 'usd', 'status': 'succeeded',
          'charge': 'ch_1', 'payment_intent': 'pi_1', 'created': 1765453600,
          'balance_transaction': {'id': 'txn_2', 'fee': 0, 'net': -1000, 'currency': 'usd'}}


def event(event_id, event_type, obj, livemode=False):
    return {'id': event_id, 'object': 'event', 'type': event_type, 'livemode': livemode,
            'data': {'object': obj}, 'created': 1765450000}


def router(routes):
    """Mock requests.request answering by URL path suffix."""
    def handler(method, url, **kwargs):
        for suffix, payload in routes.items():
            if url.endswith(suffix):
                return fake_response(payload)
        return fake_response({'error': {'message': 'No such object'}}, status=404)
    return handler


@tagged('post_install', '-at_install', 'vax_ict')
class TestStripe(IctCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.currency_id = cls.env.ref('base.USD')
        cls.provider = cls.env['payment.provider'].create({'name': 'Stripe (test)', 'code': 'none'})
        cls.payment_method = cls.env['payment.method'].create({
            'name': 'Card (test)', 'code': 'card_test', 'provider_id': cls.provider.id,
        })
        cls.stripe = cls.env['ict.integration'].create({
            'name': 'Stripe', 'connector_id': cls.env.ref('vax_ict_stripe.ict_connector_stripe').id,
            'stripe_provider_ids': [(6, 0, cls.provider.ids)],
        })
        cls.stripe._set_credential('api_key', 'rk_test_abc')
        cls.stripe._set_credential('webhook_secret', WHSEC)
        cls.stripe.action_activate()
        cls.partner = cls.env['res.partner'].create({'name': 'Buyer'})

    def payment_tx(self, reference, provider_reference, amount=50.0, state='done', **vals):
        return self.env['payment.transaction'].create(dict({
            'provider_id': self.provider.id, 'payment_method_id': self.payment_method.id,
            'amount': amount, 'currency_id': self.env.ref('base.USD').id, 'partner_id': self.partner.id,
            'reference': reference, 'provider_reference': provider_reference, 'state': state,
        }, **vals))

    def deliver(self, evt):
        return self.env['ict.event']._ingest(self.stripe, self.stripe._get_service()._envelope(evt),
                                             raw_body=json.dumps(evt), signature_valid=True)

    def test_signature(self):
        service = self.stripe._get_service()
        body = json.dumps(event('evt_1', 'payment_intent.succeeded', INTENT)).encode()
        ts = str(int(time.time()))
        sig = hmac.new(WHSEC.encode(), ts.encode() + b'.' + body, hashlib.sha256).hexdigest()
        service.verify_webhook({'stripe-signature': 't=%s,v1=%s' % (ts, sig)}, body)
        # several v1 signatures (secret rotation): one valid is enough
        service.verify_webhook({'stripe-signature': 't=%s,v1=%s,v1=%s' % (ts, '0' * 64, sig)}, body)
        old = str(int(time.time()) - 3600)
        old_sig = hmac.new(WHSEC.encode(), old.encode() + b'.' + body, hashlib.sha256).hexdigest()
        bad_headers = [
            {'stripe-signature': 't=%s,v1=%s' % (ts, '0' * 64)},
            {'stripe-signature': 't=%s,v1=%s' % (old, old_sig)},  # replayed
            {'stripe-signature': 'garbage'},
            {},
        ]
        for headers in bad_headers:
            with self.assertRaises(IctError) as err:
                service.verify_webhook(headers, body)
            self.assertEqual(err.exception.category, AUTHENTICATION)
        with self.assertRaises(IctError):
            service.verify_webhook({'stripe-signature': 't=%s,v1=%s' % (ts, sig)}, body + b'\n')

    def test_livemode_mismatch(self):
        with self.assertRaises(IctError) as err:
            self.stripe._get_service()._envelope(event('evt_live', 'payment_intent.succeeded', INTENT, livemode=True))
        self.assertEqual(err.exception.category, VALIDATION)

    def test_payment_matched_with_fees(self):
        odoo_tx = self.payment_tx('S00042-1', 'pi_1')
        ev, _c = self.deliver(event('evt_1', 'payment_intent.succeeded', INTENT))
        with patch(REQUEST, side_effect=router({'/payment_intents/pi_1': INTENT})) as mocked:
            self.run_jobs()
        tx = ev.transaction_id
        self.assertEqual(tx.status, 'success', tx.safe_error_message)
        self.assertEqual(mocked.call_args.kwargs['headers']['Authorization'], 'Bearer rk_test_abc')
        self.assertEqual((tx.odoo_model, tx.odoo_res_id), ('payment.transaction', odoo_tx.id))
        obj = self.env['vax.stripe.object'].search([('stripe_id', '=', 'pi_1')])
        self.assertEqual((obj.amount, obj.fee, obj.net), (50.0, 1.75, 48.25))
        self.assertEqual(obj.currency_id.name, 'USD')
        self.assertEqual(obj.payment_transaction_id, odoo_tx)
        self.assertNotIn('buyer@example.com', ev.sanitized_payload)
        # the same payment again (another event) updates the same record
        self.deliver(event('evt_2', 'payment_intent.succeeded', INTENT))
        with patch(REQUEST, side_effect=router({'/payment_intents/pi_1': INTENT})):
            self.run_jobs()
        self.assertEqual(self.env['vax.stripe.object'].search_count([('stripe_id', '=', 'pi_1')]), 1)
        self.assertFalse(self.env['account.move'].search([('ref', 'ilike', 'pi_1')]), "nothing posted")

    def test_match_by_reference(self):
        odoo_tx = self.payment_tx('S00042-1', False, state='pending')
        self.deliver(event('evt_1', 'payment_intent.succeeded', INTENT))
        with patch(REQUEST, side_effect=router({'/payment_intents/pi_1': INTENT})):
            self.run_jobs()
        self.assertEqual(self.env['vax.stripe.object'].search([('stripe_id', '=', 'pi_1')]).payment_transaction_id,
                         odoo_tx)

    def test_charge_refunded_lists_refunds(self):
        refund_tx = self.payment_tx('S00042-1-R', 're_1', amount=-10.0, operation='refund')
        charge = {'id': 'ch_1', 'object': 'charge', 'payment_intent': 'pi_1', 'amount_refunded': 1000}
        ev, _c = self.deliver(event('evt_r', 'charge.refunded', charge))
        with patch(REQUEST, side_effect=router({'/refunds': {'data': [REFUND], 'has_more': False}})):
            self.run_jobs()
        self.assertEqual(ev.transaction_id.status, 'success', ev.transaction_id.safe_error_message)
        refund = self.env['vax.stripe.object'].search([('stripe_id', '=', 're_1')])
        self.assertEqual((refund.object_type, refund.amount, refund.net), ('refund', 10.0, -10.0))
        self.assertEqual(refund.payment_transaction_id, refund_tx)

    def test_payout_and_dispute(self):
        payout = {'id': 'po_1', 'object': 'payout', 'amount': 120000, 'currency': 'jpy', 'status': 'paid',
                  'created': 1765450000, 'arrival_date': 1765536400, 'livemode': False,
                  'balance_transaction': {'id': 'txn_p', 'fee': 0, 'net': -120000, 'currency': 'jpy'}}
        dispute = {'id': 'dp_1', 'object': 'dispute', 'amount': 5000, 'currency': 'usd', 'status': 'needs_response',
                   'charge': 'ch_1', 'payment_intent': 'pi_1', 'created': 1765450000, 'reason': 'fraudulent',
                   'balance_transactions': [{'fee': 1500, 'net': -6500, 'currency': 'usd'}]}
        self.deliver(event('evt_p', 'payout.paid', payout))
        self.deliver(event('evt_d', 'charge.dispute.created', dispute))
        with patch(REQUEST, side_effect=router({'/payouts/po_1': payout, '/disputes/dp_1': dispute})):
            self.run_jobs()
        po = self.env['vax.stripe.object'].search([('stripe_id', '=', 'po_1')])
        self.assertEqual((po.object_type, po.amount, po.currency_code), ('payout', 120000.0, 'JPY'))
        dp = self.env['vax.stripe.object'].search([('stripe_id', '=', 'dp_1')])
        self.assertEqual((dp.amount, dp.fee, dp.net), (50.0, 15.0, -65.0))

    def test_currency_units(self):
        self.assertEqual(to_major(1234, 'usd'), 12.34)
        self.assertEqual(to_major(1234, 'jpy'), 1234.0)
        self.assertEqual(to_major(1230, 'kwd'), 1.23)

    def test_api_errors_retry_and_auth(self):
        ev, _c = self.deliver(event('evt_1', 'payment_intent.succeeded', INTENT))
        with patch(REQUEST, return_value=fake_response({'error': {'message': 'busy'}}, status=503)):
            self.run_jobs()
        self.assertEqual(ev.transaction_id.status, 'failed')
        self.assertEqual(ev.transaction_id.error_category, 'provider_server')
        self.make_due(ev.transaction_id)
        with patch(REQUEST, return_value=fake_response({'error': {'message': 'Invalid API Key provided: rk_test_***abc'}},
                                                       status=401)):
            self.run_jobs()
        tx = ev.transaction_id
        self.assertEqual(tx.status, 'dead')
        self.assertEqual(tx.incident_ids.source, 'auth_failure')
        self.assertNotIn('rk_test_abc', tx.safe_error_message)

    def test_connection_key_mode(self):
        balance = {'livemode': False, 'available': [{'amount': 1050, 'currency': 'usd'}]}
        with patch(REQUEST, return_value=fake_response(balance)):
            action = self.stripe.action_test_connection()
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('10.5 USD', action['params']['message'])
        self.stripe.environment = 'live'
        self.stripe.with_user(self.admin)._set_credential('api_key', 'rk_test_abc')
        with patch(REQUEST, return_value=fake_response(balance)):
            action = self.stripe.action_test_connection()
        self.assertEqual(action['params']['type'], 'danger')

    def test_backfill_from_events(self):
        page = {'data': [event('evt_1', 'payment_intent.succeeded', INTENT)], 'has_more': False}
        with patch(REQUEST, side_effect=router({'/events': page})) as mocked:
            self.assertEqual(self.stripe._run_backfill(self.stripe.create_date), 1)
        self.assertIn('payment_intent.succeeded', mocked.call_args.kwargs['params']['types[]'])
        # the webhook for the same event later is a duplicate
        _ev, created = self.deliver(event('evt_1', 'payment_intent.succeeded', INTENT))
        self.assertFalse(created)

    @mute_logger('odoo.addons.vax_ict_core.models.ict_reconciliation')
    def test_reconciliation(self):
        self.payment_tx('S1', 'pi_ok', 50.0)
        self.payment_tx('S2', 'pi_amount', 40.0)
        self.payment_tx('S3', 'pi_status', 30.0, state='pending')
        self.payment_tx('S4', 'pi_odoo_only', 20.0)
        self.payment_tx('S1-R', 're_ok', -10.0, operation='refund')

        def intent(pid, amount, status='succeeded', desc=None):
            return dict(INTENT, id=pid, amount=amount, amount_received=amount if status == 'succeeded' else 0,
                        status=status, description=desc)
        intents = {'data': [intent('pi_ok', 5000), intent('pi_amount', 4500), intent('pi_status', 3000),
                            intent('pi_stripe_only', 1000), intent('pi_abandoned', 999, 'requires_payment_method')],
                   'has_more': False}
        refunds = {'data': [dict(REFUND, id='re_ok')], 'has_more': False}
        run = self.env['ict.reconciliation'].create({
            'integration_id': self.stripe.id, 'date_from': fields.Datetime.now() - timedelta(days=30),
            'date_to': fields.Datetime.now() + timedelta(hours=1)})
        with patch(REQUEST, side_effect=router({'/payment_intents': intents, '/refunds': refunds})):
            run.action_run()
        self.assertEqual(run.state, 'done', run.error_message)
        result = {l.external_id: l.discrepancy_type for l in run.line_ids}
        self.assertEqual(result, {
            'pi_ok': 'matched', 'pi_amount': 'amount_mismatch', 'pi_status': 'status_mismatch',
            'pi_stripe_only': 'missing_in_odoo', 'pi_odoo_only': 'missing_in_provider', 're_ok': 'matched',
        })
        self.assertEqual(run.matched_count, 2)

    def test_every_role_can_open_the_integration_form(self):
        """Fields shown on the form must be readable by each role (regression: payment.provider)."""
        for user in (self.viewer, self.operator, self.manager, self.admin):
            Integration = self.env['ict.integration'].with_user(user)
            arch = etree.fromstring(Integration.get_views([(False, 'form')])['views']['form']['arch'])
            # fields of the form itself, not of embedded lists; group-restricted nodes are already removed
            fields = {node.get('name') for node in arch.iter('field')
                      if not any(a.tag == 'field' for a in node.iterancestors())}
            self.stripe.with_user(user).web_read({name: {} for name in fields})
