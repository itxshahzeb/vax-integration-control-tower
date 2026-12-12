"""Shopify connector service.

Admin GraphQL API with an access token (custom app or app installed on the
store). Webhooks are the REST-shaped JSON Shopify sends; GraphQL results are
normalized to the same dict so one code path imports both.

References: https://shopify.dev/docs/api/admin-graphql and
https://shopify.dev/docs/apps/build/webhooks
"""
import base64
import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timezone

from odoo import _, fields

from odoo.addons.vax_ict_core.services.base import ConnectorService
from odoo.addons.vax_ict_core.services.errors import (AUTHENTICATION, AUTHORIZATION, BUSINESS_CONFLICT,
                                                      PROVIDER_SERVER, RATE_LIMIT, VALIDATION, IctError)
from odoo.addons.vax_ict_core.services.registry import register

_logger = logging.getLogger(__name__)

DEFAULT_API_VERSION = '2025-07'
ORDER_TOPICS = {'orders/create', 'orders/updated', 'orders/paid', 'orders/cancelled'}
REFUND_TOPICS = {'refunds/create'}
WEBHOOK_TOPICS = {
    'orders/create': 'ORDERS_CREATE',
    'orders/updated': 'ORDERS_UPDATED',
    'orders/paid': 'ORDERS_PAID',
    'orders/cancelled': 'ORDERS_CANCELLED',
    'refunds/create': 'REFUNDS_CREATE',
}
PAGE_SIZE = 50
MAX_PAGES = 40  # 2,000 orders per reconciliation / backfill run
DOMAIN_RE = re.compile(r'^[a-z0-9][a-z0-9-]*\.myshopify\.com$')

ORDER_FIELDS = """
    id legacyResourceId name email createdAt updatedAt cancelledAt
    displayFinancialStatus displayFulfillmentStatus currencyCode taxesIncluded note
    totalPriceSet { shopMoney { amount currencyCode } }
    totalTaxSet { shopMoney { amount } }
    totalDiscountsSet { shopMoney { amount } }
    totalShippingPriceSet { shopMoney { amount } }
    totalRefundedSet { shopMoney { amount } }
    customer { legacyResourceId email firstName lastName phone }
    lineItems(first: 100) {
        nodes {
            id sku title quantity
            variant { legacyResourceId }
            originalUnitPriceSet { shopMoney { amount } }
            totalDiscountSet { shopMoney { amount } }
        }
    }
    refunds { legacyResourceId createdAt note totalRefundedSet { shopMoney { amount } } }
"""


def _money(node):
    try:
        return float(((node or {}).get('shopMoney') or {}).get('amount') or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _to_utc_naive(value):
    """Shopify ISO 8601 → naive UTC datetime as Odoo stores it."""
    if not value:
        return False
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return False
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _f(value):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def normalize_graphql_order(node):
    """GraphQL order → the REST webhook shape used by the importer."""
    customer = node.get('customer') or {}
    return {
        'id': int(node.get('legacyResourceId') or 0),
        'name': node.get('name'),
        'email': node.get('email') or customer.get('email'),
        'created_at': node.get('createdAt'),
        'updated_at': node.get('updatedAt'),
        'cancelled_at': node.get('cancelledAt'),
        'financial_status': (node.get('displayFinancialStatus') or '').lower() or None,
        'fulfillment_status': (node.get('displayFulfillmentStatus') or '').lower() or None,
        'currency': node.get('currencyCode') or ((node.get('totalPriceSet') or {}).get('shopMoney') or {}).get('currencyCode'),
        'taxes_included': bool(node.get('taxesIncluded')),
        'note': node.get('note'),
        'total_price': _money(node.get('totalPriceSet')),
        'total_tax': _money(node.get('totalTaxSet')),
        'total_discounts': _money(node.get('totalDiscountsSet')),
        'shipping_lines': [{'title': 'Shipping', 'price': _money(node.get('totalShippingPriceSet'))}],
        'total_refunded': _money(node.get('totalRefundedSet')),
        'customer': {
            'id': customer.get('legacyResourceId'),
            'email': customer.get('email'),
            'first_name': customer.get('firstName'),
            'last_name': customer.get('lastName'),
            'phone': customer.get('phone'),
        } if customer else None,
        'line_items': [{
            'id': li.get('id'),
            'sku': li.get('sku'),
            'title': li.get('title'),
            'quantity': li.get('quantity') or 0,
            'variant_id': (li.get('variant') or {}).get('legacyResourceId'),
            'price': _money(li.get('originalUnitPriceSet')),
            'total_discount': _money(li.get('totalDiscountSet')),
        } for li in ((node.get('lineItems') or {}).get('nodes') or [])],
        'refunds': [{
            'id': r.get('legacyResourceId'),
            'created_at': r.get('createdAt'),
            'note': r.get('note'),
            'amount': _money(r.get('totalRefundedSet')),
        } for r in (node.get('refunds') or [])],
    }


@register('shopify')
class ShopifyService(ConnectorService):
    credential_keys = [
        ('access_token', "Admin API access token", "shpat_… token of the app installed on the store"),
        ('webhook_secret', "Webhook signing secret", "The app's client secret (API secret key)"),
    ]
    sensitive_keys = ('customer', 'billing', 'shipping_address', 'contact_email', 'note_attributes')
    handled_event_types = ORDER_TOPICS | REFUND_TOPICS

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------
    @property
    def domain(self):
        domain = (self.integration.shopify_shop_domain or '').strip().lower()
        domain = re.sub(r'^https?://', '', domain).rstrip('/')
        if not DOMAIN_RE.match(domain):
            raise IctError(_("The shop domain must look like my-store.myshopify.com."), VALIDATION)
        return domain

    def graphql(self, query, variables=None):
        version = self.integration.shopify_api_version or DEFAULT_API_VERSION
        url = 'https://%s/admin/api/%s/graphql.json' % (self.domain, version)
        response = self.request('POST', url, json={'query': query, 'variables': variables or {}}, headers={
            'X-Shopify-Access-Token': self.credential('access_token'),
            'Content-Type': 'application/json',
        })
        body = response.json()
        errors = body.get('errors')
        if errors:
            codes = {((e or {}).get('extensions') or {}).get('code') for e in errors} if isinstance(errors, list) else set()
            message = '; '.join(str((e or {}).get('message', e))[:150] for e in errors) if isinstance(errors, list) \
                else str(errors)[:200]
            if 'THROTTLED' in codes:
                raise IctError(_("Shopify rate limit reached."), RATE_LIMIT, retry_after=2)
            if 'ACCESS_DENIED' in codes:
                raise IctError(_("Shopify denied access: %s", message), AUTHORIZATION)
            if 'INTERNAL_SERVER_ERROR' in codes:
                raise IctError(_("Shopify server error: %s", message), PROVIDER_SERVER)
            raise IctError(_("Shopify GraphQL error: %s", message), VALIDATION)
        return body.get('data') or {}

    def test_connection(self):
        data = self.graphql('{ shop { name myshopifyDomain currencyCode } }')
        shop = data.get('shop') or {}
        if not shop:
            raise IctError(_("Shopify returned no shop."), AUTHENTICATION)
        return _("Connected to %(name)s (%(domain)s, %(cur)s)", name=shop.get('name'),
                 domain=shop.get('myshopifyDomain'), cur=shop.get('currencyCode'))

    def webhook_setup_info(self):
        return _("Click 'Register webhooks' to subscribe %s to the URL above, or add them by hand in the Shopify "
                 "app with format JSON. The signing secret is the app's client secret.",
                 ', '.join(sorted(WEBHOOK_TOPICS)))

    def register_webhooks(self):
        url = self.integration.sudo().webhook_url
        if not url or not url.startswith('https://'):
            raise IctError(_("Shopify needs an HTTPS webhook URL. Set web.base.url to your public HTTPS address."),
                           VALIDATION)
        existing = self.graphql("""
            { webhookSubscriptions(first: 100) { nodes { id topic
                endpoint { __typename ... on WebhookHttpEndpoint { callbackUrl } } } } }""")
        have = {(n.get('topic'), ((n.get('endpoint') or {}).get('callbackUrl')))
                for n in ((existing.get('webhookSubscriptions') or {}).get('nodes') or [])}
        created = []
        for topic in WEBHOOK_TOPICS.values():
            if (topic, url) in have:
                continue
            data = self.graphql("""
                mutation($topic: WebhookSubscriptionTopic!, $sub: WebhookSubscriptionInput!) {
                    webhookSubscriptionCreate(topic: $topic, webhookSubscription: $sub) {
                        webhookSubscription { id } userErrors { field message }
                    }
                }""", {'topic': topic, 'sub': {'callbackUrl': url, 'format': 'JSON'}})
            errors = ((data.get('webhookSubscriptionCreate') or {}).get('userErrors') or [])
            if errors:
                raise IctError(_("Shopify refused webhook %(t)s: %(e)s", t=topic, e=errors[0].get('message')),
                               VALIDATION)
            created.append(topic)
        return _("%s webhook(s) registered.", len(created)) if created else _("All webhooks were already registered.")

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------
    def verify_webhook(self, headers, raw_body):
        signature = headers.get('x-shopify-hmac-sha256') or ''
        secret = self.integration._get_credential('webhook_secret')
        if not signature or not secret:
            raise IctError("Missing Shopify signature or secret", AUTHENTICATION)
        digest = base64.b64encode(hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()).decode()
        if not hmac.compare_digest(digest, signature.strip()):
            raise IctError("Invalid Shopify signature", AUTHENTICATION)
        shop = (headers.get('x-shopify-shop-domain') or '').lower()
        if shop and self.integration.shopify_shop_domain and shop != self.domain:
            raise IctError("Webhook from another shop", AUTHENTICATION)

    def parse_webhook(self, headers, raw_body):
        try:
            payload = json.loads(raw_body or b'{}')
        except ValueError as exc:
            raise IctError("Body is not JSON", VALIDATION) from exc
        topic = headers.get('x-shopify-topic') or ''
        event_id = headers.get('x-shopify-webhook-id') or headers.get('x-shopify-event-id')
        if not event_id:
            raise IctError("Missing X-Shopify-Webhook-Id", VALIDATION)
        return self._envelope(topic, payload, event_id)

    def _envelope(self, topic, payload, event_id):
        if topic in REFUND_TOPICS:
            external_id, reference = payload.get('id'), str(payload.get('order_id') or '')
        else:
            external_id, reference = payload.get('id'), payload.get('name')
        return {'provider_event_id': event_id, 'event_type': topic, 'external_id': external_id,
                'external_reference': reference, 'payload': payload}

    def fetch_order(self, order_id):
        data = self.graphql('query($id: ID!) { order(id: $id) { %s } }' % ORDER_FIELDS,
                            {'id': 'gid://shopify/Order/%s' % order_id})
        node = data.get('order')
        if not node:
            raise IctError(_("Shopify order %s was not found.", order_id), VALIDATION)
        return normalize_graphql_order(node)

    def fetch_payload(self, transaction):
        if transaction.event_type in REFUND_TOPICS:
            order = self.fetch_order(transaction.external_reference)
            refund = next((r for r in order['refunds'] if str(r['id']) == str(transaction.external_id)), None)
            if not refund:
                raise IctError(_("Refund %s was not found on the order.", transaction.external_id), VALIDATION)
            return {'id': refund['id'], 'order_id': order['id'], 'created_at': refund['created_at'],
                    'note': refund['note'], '_amount': refund['amount'], '_order': order}
        return self.fetch_order(transaction.external_id)

    # ------------------------------------------------------------------
    # Processing
    # ------------------------------------------------------------------
    def process(self, transaction, payload, replay=False):
        topic = transaction.event_type
        if topic in ORDER_TOPICS:
            order, message = self._upsert_order(payload, replay=replay)
        elif topic in REFUND_TOPICS:
            order, message = self._record_refund(payload)
        else:
            return {'message': _("Event type %s is not processed.", topic)}
        return {'odoo_model': 'sale.order', 'odoo_res_id': order.id, 'message': message}

    def _company_env(self):
        company = self.integration.company_id
        return self.env(context=dict(self.env.context, allowed_company_ids=[company.id],
                                     tracking_disable=True, mail_create_nosubscribe=True), su=True)

    def _find_order(self, env, order_id):
        return env['sale.order'].search([('vax_ict_integration_id', '=', self.integration.id),
                                         ('vax_shopify_order_id', '=', str(order_id))], limit=1)

    def _upsert_order(self, data, replay=False):
        env = self._company_env()
        integration = self.integration
        order_id = data.get('id')
        if not order_id:
            raise IctError(_("The payload has no order ID."), VALIDATION)
        order = self._find_order(env, order_id)
        if order and not replay and order.vax_shopify_updated_at and data.get('updated_at') \
                and _to_utc_naive(data['updated_at']) and _to_utc_naive(order.vax_shopify_updated_at) \
                and _to_utc_naive(data['updated_at']) < _to_utc_naive(order.vax_shopify_updated_at):
            return order, _("Older than the data already imported; skipped.")

        status_vals = {
            'vax_shopify_order_name': data.get('name'),
            'vax_shopify_updated_at': data.get('updated_at'),
            'vax_shopify_financial_status': data.get('financial_status'),
            'vax_shopify_fulfillment_status': data.get('fulfillment_status'),
            'vax_shopify_cancelled': bool(data.get('cancelled_at')),
            'vax_shopify_total': _f(data.get('total_price')),
        }
        if not order:
            vals = self._order_vals(env, data)
            vals.update(status_vals, vax_ict_integration_id=integration.id, vax_shopify_order_id=str(order_id),
                        vax_shopify_created_at=_to_utc_naive(data.get('created_at')))
            order = env['sale.order'].create(vals)
            message = _("Created %s", order.name)
        else:
            link, _rec = env['ict.record.link']._find(integration, 'order', order_id)
            edited = link and order.write_date and link.synced_at and order.write_date > link.synced_at
            if order.state in ('draft', 'sent') and not edited:
                vals = self._order_vals(env, data)
                lines = vals.pop('order_line')
                for key in ('partner_id', 'company_id'):
                    vals.pop(key)
                if vals.get('pricelist_id') == order.pricelist_id.id:
                    vals.pop('pricelist_id')
                order.write(dict(vals, **status_vals))
                # lines last, so header changes cannot recompute their prices or taxes
                order.write({'order_line': [(5, 0, 0)] + lines})
                message = _("Updated %s", order.name)
            else:
                order.write(status_vals)
                message = _("%s is confirmed or edited in Odoo: status recorded, lines kept.", order.name)
        for refund in data.get('refunds') or []:
            self._store_refund(env, order, refund.get('id'), refund.get('amount'), refund.get('created_at'),
                               refund.get('note'))
        message = self._apply_policies(order, data, message)
        env['ict.record.link']._link(integration, 'order', order_id, order, reference=data.get('name'),
                                     updated_at=data.get('updated_at'))
        return order, message

    def _apply_policies(self, order, data, message):
        integration = self.integration
        if data.get('cancelled_at'):
            if integration.shopify_cancel_policy == 'cancel_quotation' and order.state in ('draft', 'sent'):
                order._action_cancel()
                return message + ' · ' + _("cancelled")
            return message + ' · ' + _("cancelled in Shopify (recorded)")
        if integration.shopify_confirm_paid and data.get('financial_status') in ('paid', 'partially_refunded',
                                                                                 'refunded') \
                and order.state in ('draft', 'sent'):
            order.action_confirm()
            return message + ' · ' + _("confirmed")
        return message

    def _order_vals(self, env, data):
        integration = self.integration
        company = integration.company_id
        currency_code = (data.get('currency') or company.currency_id.name).upper()
        pricelist = self._pricelist(env, currency_code)
        lines = []
        computed = 0.0
        for li in data.get('line_items') or []:
            qty = _f(li.get('quantity'))
            if qty <= 0:
                continue
            price = _f(li.get('price'))
            discount_amount = _f(li.get('total_discount'))
            gross = price * qty
            discount = round(100.0 * discount_amount / gross, 6) if gross and discount_amount else 0.0
            product = self._product(env, li)
            lines.append((0, 0, {
                'product_id': product.id,
                'name': li.get('title') or product.display_name,
                'product_uom_qty': qty,
                'price_unit': price,
                'technical_price_unit': price,
                'discount': discount,
                'tax_ids': [(6, 0, [])],
            }))
            computed += gross - discount_amount
        charges = integration.shopify_charges_product_id
        shipping = sum(_f(s['discounted_price'] if s.get('discounted_price') is not None else s.get('price'))
                       for s in data.get('shipping_lines') or [])
        extra = []
        if shipping:
            extra.append((_("Shipping"), shipping))
        if not data.get('taxes_included') and _f(data.get('total_tax')):
            extra.append((_("Taxes"), _f(data.get('total_tax'))))
        total = _f(data.get('total_price'))
        adjustment = round(total - computed - sum(a for _n, a in extra), 2)
        if abs(adjustment) >= 0.01:
            extra.append((_("Order discounts and rounding"), adjustment))
        if extra and not charges:
            raise IctError(_("Set the shipping / tax product on the integration."), VALIDATION)
        for name, amount in extra:
            lines.append((0, 0, {'product_id': charges.id, 'name': name, 'product_uom_qty': 1,
                                 'price_unit': amount, 'technical_price_unit': amount, 'tax_ids': [(6, 0, [])]}))
        vals = {
            'partner_id': self._partner(env, data).id,
            'company_id': company.id,
            'client_order_ref': data.get('name'),
            'date_order': _to_utc_naive(data.get('created_at')) or fields.Datetime.now(),
            'pricelist_id': pricelist.id,
            'origin': _("Shopify %s", data.get('name') or data.get('id')),
            'order_line': lines,
        }
        if data.get('note'):
            vals['note'] = data['note']
        vals.update(env['ict.mapping']._apply(integration, 'sale.order', data))
        return vals

    def _pricelist(self, env, currency_code):
        company = self.integration.company_id
        currency = env['res.currency'].search([('name', '=', currency_code)], limit=1)
        if not currency:
            raise IctError(_("Currency %s is not active in Odoo.", currency_code), VALIDATION)
        pricelist = env['product.pricelist'].search([('currency_id', '=', currency.id),
                                                     ('company_id', 'in', (company.id, False))], limit=1)
        if not pricelist and currency != company.currency_id:
            raise IctError(_("Create a pricelist in %s for Shopify orders in that currency.", currency_code),
                           VALIDATION)
        return pricelist

    def _product(self, env, line):
        integration = self.integration
        Link = env['ict.record.link']
        variant_id = line.get('variant_id')
        if variant_id:
            _link, product = Link._find(integration, 'product', variant_id)
            if product:
                return product
        sku = (line.get('sku') or '').strip()
        product = env['product.product']
        if sku:
            product = product.search([('default_code', '=', sku), ('sale_ok', '=', True),
                                      ('company_id', 'in', (integration.company_id.id, False))], limit=2)
            if len(product) > 1:
                raise IctError(_("Several Odoo products have the reference %s.", sku), BUSINESS_CONFLICT)
        if product:
            if variant_id:
                Link._link(integration, 'product', variant_id, product, reference=sku)
            return product
        if integration.shopify_fallback_product_id:
            return integration.shopify_fallback_product_id
        raise IctError(_("No Odoo product with reference '%(sku)s' (%(title)s). Create or map it, then retry.",
                         sku=sku or _("no SKU"), title=line.get('title')), VALIDATION)

    def _partner(self, env, data):
        integration = self.integration
        Link = env['ict.record.link']
        customer = data.get('customer') or {}
        customer_id = customer.get('id')
        if customer_id:
            _link, partner = Link._find(integration, 'customer', customer_id)
            if partner:
                return partner
        email = (customer.get('email') or data.get('email') or '').strip().lower()
        Partner = env['res.partner']
        partner = Partner.search([('email', '=ilike', email), ('company_id', 'in', (integration.company_id.id, False))],
                                 limit=1) if email else Partner
        if not partner:
            if not integration.shopify_create_customers:
                raise IctError(_("Customer %s does not exist in Odoo and creating customers is off.",
                                 email or customer_id), VALIDATION)
            name = ' '.join(filter(None, [customer.get('first_name'), customer.get('last_name')])) \
                or email or _("Shopify customer %s", customer_id or data.get('name'))
            partner = Partner.create({'name': name, 'email': email or False, 'phone': customer.get('phone') or False})
        if customer_id:
            Link._link(integration, 'customer', customer_id, partner)
        return partner

    def _record_refund(self, data):
        env = self._company_env()
        order_id = data.get('order_id')
        order = self._find_order(env, order_id)
        if not order:
            # The refund arrived before the order: import the order first.
            order, _msg = self._upsert_order(data.get('_order') or self.fetch_order(order_id))
        amount = data.get('_amount')
        if amount is None:
            amount = sum(_f(t.get('amount')) for t in data.get('transactions') or []
                         if t.get('kind') == 'refund' and t.get('status') == 'success')
        self._store_refund(env, order, data.get('id'), amount, data.get('created_at'), data.get('note'))
        return order, _("Refund of %(amount)s recorded on %(order)s", amount=amount, order=order.name)

    def _store_refund(self, env, order, refund_id, amount, created_at, note):
        if not refund_id:
            return
        Refund = env['vax.shopify.refund']
        refund = Refund.search([('integration_id', '=', self.integration.id),
                                ('shopify_refund_id', '=', str(refund_id))], limit=1)
        vals = {'order_id': order.id, 'amount': _f(amount), 'refunded_at': _to_utc_naive(created_at),
                'note': (note or '')[:250]}
        if refund:
            refund.write(vals)
        else:
            Refund.create(dict(vals, integration_id=self.integration.id, shopify_refund_id=str(refund_id)))

    # ------------------------------------------------------------------
    # Backfill and reconciliation
    # ------------------------------------------------------------------
    def _iter_orders(self, query):
        self.truncated = False
        after = None
        for _page in range(MAX_PAGES):
            data = self.graphql("""
                query($q: String!, $after: String) {
                    orders(first: %d, after: $after, query: $q, sortKey: CREATED_AT) {
                        pageInfo { hasNextPage endCursor }
                        nodes { %s }
                    }
                }""" % (PAGE_SIZE, ORDER_FIELDS), {'q': query, 'after': after})
            orders = data.get('orders') or {}
            for node in orders.get('nodes') or []:
                yield normalize_graphql_order(node)
            info = orders.get('pageInfo') or {}
            if not info.get('hasNextPage'):
                return
            after = info.get('endCursor')
        self.truncated = True

    @staticmethod
    def _iso(dt):
        return dt.replace(microsecond=0).isoformat() + 'Z'

    def backfill(self, date_from, date_to=None):
        query = "updated_at:>='%s'" % self._iso(date_from)
        if date_to:
            query += " updated_at:<='%s'" % self._iso(date_to)
        envelopes = []
        for order in self._iter_orders(query):
            event_id = 'backfill:order:%s:%s' % (order['id'], order['updated_at'])
            envelopes.append(self._envelope('orders/updated', order, event_id))
        return envelopes

    def reconciliation_fields(self):
        return ['financial_status', 'refunded']

    def fetch_external_records(self, date_from, date_to):
        query = "created_at:>='%s' created_at:<='%s'" % (self._iso(date_from), self._iso(date_to))
        return [{
            'key': str(o['id']),
            'secondary_key': o['name'],
            'amount': o['total_price'],
            'currency': o['currency'],
            'status': 'cancelled' if o['cancelled_at'] else 'open',
            'date': _to_utc_naive(o['created_at']),
            'values': {'financial_status': o['financial_status'], 'refunded': '%.2f' % o['total_refunded']},
        } for o in self._iter_orders(query)]

    def fetch_odoo_records(self, date_from, date_to):
        orders = self.env['sale.order'].sudo().search([
            ('vax_ict_integration_id', '=', self.integration.id),
            ('vax_shopify_created_at', '>=', date_from), ('vax_shopify_created_at', '<=', date_to)])
        return [{
            'key': o.vax_shopify_order_id,
            'secondary_key': o.vax_shopify_order_name,
            'amount': o.amount_total,
            'currency': o.currency_id.name,
            'status': 'cancelled' if o.state == 'cancel' else 'open',
            'date': o.vax_shopify_created_at,
            'odoo_model': 'sale.order',
            'odoo_res_id': o.id,
            'name': o.name,
            'values': {'financial_status': o.vax_shopify_financial_status,
                       'refunded': '%.2f' % o.vax_shopify_refunded_amount},
        } for o in orders]
