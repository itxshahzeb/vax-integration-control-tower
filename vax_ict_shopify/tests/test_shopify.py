import base64
import copy
import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged
from odoo.tools import config, mute_logger

from odoo.addons.vax_ict_core.services.errors import AUTHENTICATION, RATE_LIMIT, IctError
from odoo.addons.vax_ict_core.tests.common import TEST_KEY, IctCommon, fake_response

REQUEST = 'odoo.addons.vax_ict_core.services.base.requests.request'
SECRET = 'shpss_test_secret'
DOMAIN = 'test-store.myshopify.com'

ORDER = {
    'id': 5001, 'name': '#1001', 'email': 'Jane@Example.com',
    'created_at': '2026-12-10T10:00:00-05:00', 'updated_at': '2026-12-10T10:05:00-05:00',
    'cancelled_at': None, 'financial_status': 'paid', 'fulfillment_status': None, 'currency': 'USD',
    'taxes_included': False, 'note': 'Leave at the door',
    'total_price': '57.50', 'subtotal_price': '45.00', 'total_tax': '4.50', 'total_discounts': '5.00',
    'line_items': [
        {'id': 1, 'sku': 'SKU-1', 'title': 'Mug', 'quantity': 2, 'price': '20.00', 'variant_id': 900,
         'total_discount': '5.00'},
        {'id': 2, 'sku': 'SKU-2', 'title': 'Spoon', 'quantity': 1, 'price': '10.00', 'variant_id': 901,
         'total_discount': '0.00'},
    ],
    'shipping_lines': [{'title': 'Standard', 'price': '8.00', 'discounted_price': '8.00'}],
    'customer': {'id': 77, 'email': 'jane@example.com', 'first_name': 'Jane', 'last_name': 'Doe', 'phone': None},
}


def gql_order(order, cancelled=False, financial='PAID', refunded='0.00'):
    return {
        'id': 'gid://shopify/Order/%s' % order['id'], 'legacyResourceId': str(order['id']), 'name': order['name'],
        'email': order['email'], 'createdAt': '2026-12-10T15:00:00Z', 'updatedAt': '2026-12-10T15:05:00Z',
        'cancelledAt': '2026-12-10T16:00:00Z' if cancelled else None,
        'displayFinancialStatus': financial, 'displayFulfillmentStatus': 'UNFULFILLED', 'currencyCode': 'USD',
        'taxesIncluded': False, 'note': None,
        'totalPriceSet': {'shopMoney': {'amount': order['total_price'], 'currencyCode': 'USD'}},
        'totalTaxSet': {'shopMoney': {'amount': order['total_tax']}},
        'totalDiscountsSet': {'shopMoney': {'amount': order['total_discounts']}},
        'totalShippingPriceSet': {'shopMoney': {'amount': '8.00'}},
        'totalRefundedSet': {'shopMoney': {'amount': refunded}},
        'customer': {'legacyResourceId': '77', 'email': 'jane@example.com', 'firstName': 'Jane', 'lastName': 'Doe',
                     'phone': None},
        'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/%s' % li['id'], 'sku': li['sku'], 'title': li['title'],
             'quantity': li['quantity'], 'variant': {'legacyResourceId': str(li['variant_id'])},
             'originalUnitPriceSet': {'shopMoney': {'amount': li['price']}},
             'totalDiscountSet': {'shopMoney': {'amount': li['total_discount']}}} for li in order['line_items']]},
        'refunds': [],
    }


@tagged('post_install', '-at_install', 'vax_ict')
class TestShopify(IctCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.shop = cls.env['ict.integration'].create({
            'name': 'Shop', 'connector_id': cls.env.ref('vax_ict_shopify.ict_connector_shopify').id,
            'shopify_shop_domain': DOMAIN, 'retry_limit': 2,
        })
        cls.shop._set_credential('access_token', 'shpat_token')
        cls.shop._set_credential('webhook_secret', SECRET)
        cls.shop.action_activate()
        cls.env.company.currency_id = cls.env.ref('base.USD')
        cls.mug = cls.env['product.product'].create({'name': 'Mug', 'default_code': 'SKU-1', 'list_price': 99})
        cls.spoon = cls.env['product.product'].create({'name': 'Spoon', 'default_code': 'SKU-2', 'list_price': 99})

    def deliver(self, topic, payload, webhook_id):
        return self.env['ict.event']._ingest(self.shop, self.shop._get_service()._envelope(topic, payload, webhook_id),
                                             signature_valid=True)

    def order_of(self, event):
        return self.env['sale.order'].browse(event.transaction_id.odoo_res_id)

    def test_signature(self):
        service = self.shop._get_service()
        body = json.dumps(ORDER).encode()
        good = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
        service.verify_webhook({'x-shopify-hmac-sha256': good, 'x-shopify-shop-domain': DOMAIN}, body)
        for headers in ({'x-shopify-hmac-sha256': good[:-2] + 'xx'}, {},
                        {'x-shopify-hmac-sha256': good, 'x-shopify-shop-domain': 'evil.myshopify.com'}):
            with self.assertRaises(IctError) as err:
                service.verify_webhook(headers, body)
            self.assertEqual(err.exception.category, AUTHENTICATION)
        with self.assertRaises(IctError):
            service.verify_webhook({'x-shopify-hmac-sha256': good}, body + b' ')  # body altered

    def test_order_import(self):
        event, _c = self.deliver('orders/create', ORDER, 'wh-1')
        self.run_jobs()
        tx = event.transaction_id
        self.assertEqual(tx.status, 'success', tx.safe_error_message)
        order = self.order_of(event)
        self.assertEqual(order.vax_shopify_order_id, '5001')
        self.assertEqual(order.client_order_ref, '#1001')
        self.assertEqual(order.partner_id.email, 'jane@example.com')
        self.assertAlmostEqual(order.amount_total, 57.50)
        mug_line = order.order_line.filtered(lambda l: l.product_id == self.mug)
        self.assertEqual(mug_line.price_unit, 20.0)
        self.assertAlmostEqual(mug_line.discount, 12.5)
        self.assertFalse(order.order_line.tax_id)
        self.assertEqual(sorted(order.order_line.filtered(
            lambda l: l.product_id == self.shop.shopify_charges_product_id).mapped('name')), ['Shipping', 'Taxes'])
        self.assertEqual(order.state, 'draft')
        self.assertNotIn('jane@example.com', event.sanitized_payload)
        links = self.env['ict.record.link'].search([('integration_id', '=', self.shop.id)])
        self.assertEqual(set(links.mapped('external_type')), {'order', 'customer', 'product'})

    def test_idempotent_updates_and_replay(self):
        self.deliver('orders/create', ORDER, 'wh-1')
        self.run_jobs()
        updated = copy.deepcopy(ORDER)
        updated['line_items'][1]['quantity'] = 3
        updated['total_price'] = '77.50'
        updated['updated_at'] = '2026-12-10T11:00:00-05:00'
        event, _c = self.deliver('orders/updated', updated, 'wh-2')
        self.run_jobs()
        orders = self.env['sale.order'].search([('vax_shopify_order_id', '=', '5001')])
        self.assertEqual(len(orders), 1)
        self.assertAlmostEqual(orders.amount_total, 77.50)
        # an older event arriving late does not roll the order back
        stale, _c = self.deliver('orders/updated', ORDER, 'wh-0')
        self.run_jobs()
        self.assertIn('Older', stale.transaction_id.result_message)
        self.assertAlmostEqual(orders.amount_total, 77.50)
        # replay re-applies without a second order
        with patch(REQUEST, return_value=fake_response({'data': {'order': gql_order(updated)}})):
            event.transaction_id.with_user(self.manager)._request_recovery('replay', 'check')
            self.run_jobs()
        self.assertEqual(event.transaction_id.status, 'success')
        self.assertEqual(self.env['sale.order'].search_count([('vax_shopify_order_id', '=', '5001')]), 1)

    def test_confirmed_order_not_overwritten(self):
        self.shop.shopify_confirm_paid = True
        event, _c = self.deliver('orders/create', ORDER, 'wh-1')
        self.run_jobs()
        order = self.order_of(event)
        self.assertEqual(order.state, 'sale')
        updated = dict(ORDER, total_price='999.00', financial_status='partially_refunded',
                       updated_at='2026-12-10T12:00:00-05:00')
        update, _c = self.deliver('orders/updated', updated, 'wh-2')
        self.run_jobs()
        self.assertAlmostEqual(order.amount_total, 57.50, msg="confirmed order lines are kept")
        self.assertEqual(order.vax_shopify_financial_status, 'partially_refunded')
        self.assertIn('lines kept', update.transaction_id.result_message)

    def test_unknown_sku_then_retry(self):
        payload = copy.deepcopy(ORDER)
        payload['line_items'][0]['sku'] = 'NEW-SKU'
        payload['line_items'][0]['variant_id'] = 999
        event, _c = self.deliver('orders/create', payload, 'wh-9')
        self.run_jobs()
        tx = event.transaction_id
        self.assertEqual(tx.status, 'dead')
        self.assertEqual(tx.error_category, 'validation')
        self.assertIn('NEW-SKU', tx.safe_error_message)
        self.assertFalse(self.env['sale.order'].search([('vax_shopify_order_id', '=', '5001')]))
        self.env['product.product'].create({'name': 'New', 'default_code': 'NEW-SKU'})
        tx.with_user(self.operator)._request_recovery('retry', 'Created NEW-SKU')
        self.run_jobs()
        self.assertEqual(tx.status, 'success')

    def test_cancel_policy(self):
        self.shop.shopify_cancel_policy = 'cancel_quotation'
        event, _c = self.deliver('orders/create', ORDER, 'wh-1')
        self.run_jobs()
        cancelled = dict(ORDER, cancelled_at='2026-12-10T12:00:00-05:00', updated_at='2026-12-10T12:00:00-05:00')
        self.deliver('orders/cancelled', cancelled, 'wh-2')
        self.run_jobs()
        order = self.order_of(event)
        self.assertEqual(order.state, 'cancel')
        self.assertTrue(order.vax_shopify_cancelled)

    def test_refund_before_order(self):
        refund = {'id': 3001, 'order_id': 5001, 'created_at': '2026-12-10T13:00:00-05:00', 'note': 'broken',
                  'transactions': [{'kind': 'refund', 'status': 'success', 'amount': '20.00'},
                                   {'kind': 'refund', 'status': 'failure', 'amount': '5.00'}]}
        with patch(REQUEST, return_value=fake_response({'data': {'order': gql_order(ORDER)}})) as mocked:
            event, _c = self.deliver('refunds/create', refund, 'wh-r1')
            self.run_jobs()
        tx = event.transaction_id
        self.assertEqual(tx.status, 'success', tx.safe_error_message)
        self.assertEqual(mocked.call_args.kwargs['headers']['X-Shopify-Access-Token'], 'shpat_token')
        order = self.env['sale.order'].search([('vax_shopify_order_id', '=', '5001')])
        self.assertEqual(order.vax_shopify_refunded_amount, 20.0)
        # the same refund again does not double count
        self.deliver('refunds/create', refund, 'wh-r2')
        self.run_jobs()
        self.assertEqual(order.vax_shopify_refunded_amount, 20.0)

    def test_connection_and_errors(self):
        shop = {'data': {'shop': {'name': 'Test', 'myshopifyDomain': DOMAIN, 'currencyCode': 'USD'}}}
        with patch(REQUEST, return_value=fake_response(shop)) as mocked:
            action = self.shop.action_test_connection()
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('/admin/api/2025-07/graphql.json', mocked.call_args.args[1])
        with patch(REQUEST, return_value=fake_response({}, status=401)):
            action = self.shop.action_test_connection()
        self.assertEqual(action['params']['type'], 'danger')
        self.assertNotIn('shpat_token', action['params']['message'])
        throttled = {'errors': [{'message': 'Throttled', 'extensions': {'code': 'THROTTLED'}}]}
        with patch(REQUEST, return_value=fake_response(throttled)):
            with self.assertRaises(IctError) as err:
                self.shop._get_service().test_connection()
        self.assertEqual(err.exception.category, RATE_LIMIT)
        self.shop.shopify_shop_domain = 'https://evil.com'
        with self.assertRaises(IctError):
            self.shop._get_service().test_connection()

    def test_register_webhooks_needs_https(self):
        self.env['ir.config_parameter'].set_param('web.base.url', 'http://localhost:8069')
        with self.assertRaisesRegex(UserError, 'HTTPS') as err:
            self.shop.action_shopify_register_webhooks()
        self.assertIs(type(err.exception), UserError, "shown by the web client as a warning")

    def test_backfill_dedupes(self):
        page = {'data': {'orders': {'pageInfo': {'hasNextPage': False, 'endCursor': None},
                                    'nodes': [gql_order(ORDER)]}}}
        with patch(REQUEST, return_value=fake_response(page)):
            self.assertEqual(self.shop._run_backfill(fields.Datetime.now() - timedelta(days=1)), 1)
            self.assertEqual(self.shop._run_backfill(fields.Datetime.now() - timedelta(days=1)), 0)
        self.run_jobs()
        self.assertEqual(self.env['sale.order'].search_count([('vax_shopify_order_id', '=', '5001')]), 1)

    @mute_logger('odoo.addons.vax_ict_core.models.ict_reconciliation')
    def test_reconciliation(self):
        self.deliver('orders/create', ORDER, 'wh-1')
        other = dict(copy.deepcopy(ORDER), id=5002, name='#1002')
        self.deliver('orders/create', other, 'wh-2')
        self.run_jobs()
        missing_in_odoo = dict(copy.deepcopy(ORDER), id=5003, name='#1003')
        changed = dict(copy.deepcopy(ORDER), total_price='60.00')
        page = {'data': {'orders': {'pageInfo': {'hasNextPage': False, 'endCursor': None},
                                    'nodes': [gql_order(changed), gql_order(missing_in_odoo)]}}}
        run = self.env['ict.reconciliation'].create({
            'integration_id': self.shop.id, 'date_from': '2026-12-09 00:00:00', 'date_to': '2026-12-11 00:00:00'})
        with patch(REQUEST, return_value=fake_response(page)):
            run.action_run()
        self.assertEqual(run.state, 'done', run.error_message)
        types = sorted(run.line_ids.mapped('discrepancy_type'))
        self.assertEqual(types, ['amount_mismatch', 'missing_in_odoo', 'missing_in_provider'])
        line = run.line_ids.filtered(lambda l: l.discrepancy_type == 'amount_mismatch')
        self.assertAlmostEqual(line.difference_amount, 2.5)
        self.assertEqual(line.odoo_model, 'sale.order')


@tagged('post_install', '-at_install', 'vax_ict')
class TestShopifyWebhook(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        had = 'ict_encryption_key' in config.options
        saved = config.options.get('ict_encryption_key')
        config.options['ict_encryption_key'] = TEST_KEY
        if had:
            cls.addClassCleanup(config.options.__setitem__, 'ict_encryption_key', saved)
        else:
            cls.addClassCleanup(config.options.pop, 'ict_encryption_key', None)
        cls.shop = cls.env['ict.integration'].create({
            'name': 'Shop', 'connector_id': cls.env.ref('vax_ict_shopify.ict_connector_shopify').id,
            'shopify_shop_domain': DOMAIN})
        cls.shop._set_credential('access_token', 'shpat_token')
        cls.shop._set_credential('webhook_secret', SECRET)
        cls.shop.action_activate()

    @mute_logger('odoo.addons.vax_ict_core.models.ict_event')
    def test_endpoint(self):
        body = json.dumps(ORDER).encode()
        signature = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
        url = '/ict/webhook/%s' % self.shop.sudo().webhook_token
        headers = {'Content-Type': 'application/json', 'X-Shopify-Topic': 'orders/create',
                   'X-Shopify-Hmac-Sha256': signature, 'X-Shopify-Shop-Domain': DOMAIN,
                   'X-Shopify-Webhook-Id': 'b54557e4-bdd9-4b37-8a5f-bf7d70bcd043'}
        self.assertEqual(self.url_open(url, data=body, headers=headers).json()['duplicate'], False)
        self.assertEqual(self.url_open(url, data=body, headers=headers).json()['duplicate'], True)
        event = self.env['ict.event'].search([('integration_id', '=', self.shop.id)])
        self.assertEqual((event.event_type, event.external_id, event.external_reference),
                         ('orders/create', '5001', '#1001'))
        headers['X-Shopify-Hmac-Sha256'] = 'forged'
        self.assertEqual(self.url_open(url, data=body, headers=headers).status_code, 401)
