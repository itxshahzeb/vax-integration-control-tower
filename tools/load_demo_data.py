"""Demo data for Integration Control Tower. No network: Shopify orders come from
webhook-style payloads, provider fetches are patched.

    odoo-bin shell -c <conf> -d <db> --no-http < tools/load_demo_data.py
"""
import copy
import json
import random
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.addons.vax_ict_core.services.errors import AUTHENTICATION, NETWORK, IctError
from odoo.addons.vax_ict_shopify.services.shopify import ShopifyService
from odoo.addons.vax_ict_stripe.services.stripe import StripeService

random.seed(19)
env = env(context=dict(env.context, tracking_disable=True))  # noqa: F821
now = fields.Datetime.now()
company = env.company
owner = env.ref('base.user_admin')
Integration = env['ict.integration']
if Integration.search([('name', 'like', '[Demo]')]):
    raise SystemExit("Demo data already loaded.")

# ---------------------------------------------------------------- products
SKUS = [('DEMO-MUG', 'Ceramic mug', 12.0), ('DEMO-TEE', 'Cotton T-shirt', 18.0), ('DEMO-CAP', 'Baseball cap', 15.0),
        ('DEMO-BAG', 'Tote bag', 22.0), ('DEMO-BOT', 'Steel bottle', 25.0)]
for code, name, price in SKUS:
    if not env['product.product'].search([('default_code', '=', code)]):
        env['product.product'].create({'name': name, 'default_code': code, 'list_price': price})

# ---------------------------------------------------------------- integrations
shop = Integration.create({
    'name': '[Demo] Shopify store', 'connector_id': env.ref('vax_ict_shopify.ict_connector_shopify').id,
    'shopify_shop_domain': 'demo-store.myshopify.com', 'environment': 'test', 'active_health_check': False,
    'retry_limit': 4, 'owner_id': owner.id,
})
shop._set_credential('access_token', 'shpat_demo_token')
shop._set_credential('webhook_secret', 'shpss_demo_secret')
shop.action_activate()

provider = env['payment.provider'].search([('code', '=', 'none')], limit=1) or \
    env['payment.provider'].create({'name': 'Demo provider', 'code': 'none'})
stripe = Integration.create({
    'name': '[Demo] Stripe (test mode)', 'connector_id': env.ref('vax_ict_stripe.ict_connector_stripe').id,
    'environment': 'test', 'active_health_check': False, 'stripe_provider_ids': [(6, 0, provider.ids)],
    'owner_id': owner.id,
})
stripe._set_credential('api_key', 'rk_test_demo')
stripe._set_credential('webhook_secret', 'whsec_demo')
stripe.action_activate()

# ---------------------------------------------------------------- Shopify orders
FIRST = ['Ayesha', 'Bilal', 'Sara', 'Omar', 'Hina', 'Imran', 'Zara', 'Ali', 'Fatima', 'Hamza']
LAST = ['Khan', 'Ahmed', 'Malik', 'Raza', 'Shah']


def order_payload(n, unknown_sku=False):
    lines, subtotal = [], 0.0
    for idx, (code, name, price) in enumerate(random.sample(SKUS, random.randint(1, 3))):
        qty = random.randint(1, 3)
        lines.append({'id': n * 10 + idx, 'sku': 'NEW-SKU-%s' % n if unknown_sku and idx == 0 else code,
                      'title': name, 'quantity': qty, 'price': '%.2f' % price, 'variant_id': 7000 + SKUS.index((code, name, price)),
                      'total_discount': '0.00'})
        subtotal += qty * price
    tax = round(subtotal * 0.1, 2)
    first, last = random.choice(FIRST), random.choice(LAST)
    created = now - timedelta(hours=random.randint(1, 160))
    stamp = created.strftime('%Y-%m-%dT%H:%M:%SZ')
    return {
        'id': 900000 + n, 'name': '#%s' % (1000 + n), 'email': '%s.%s@example.com' % (first.lower(), last.lower()),
        'created_at': stamp, 'updated_at': stamp, 'cancelled_at': None,
        'financial_status': random.choice(['paid', 'paid', 'paid', 'pending']), 'fulfillment_status': None,
        'currency': company.currency_id.name, 'taxes_included': False,
        'total_price': '%.2f' % (subtotal + tax + 5), 'total_tax': '%.2f' % tax, 'total_discounts': '0.00',
        'line_items': lines, 'shipping_lines': [{'title': 'Standard', 'price': '5.00'}],
        'customer': {'id': 5000 + n, 'email': '%s.%s@example.com' % (first.lower(), last.lower()),
                     'first_name': first, 'last_name': last},
    }, created


service = shop._get_service()
Event = env['ict.event'].sudo()
created_at = {}
payloads = []
for n in range(1, 31):
    payload, created = order_payload(n, unknown_sku=n in (7, 19, 26))
    payloads.append(payload)
    event, _new = Event._ingest(shop, service._envelope('orders/create', payload, 'wh-demo-%s' % n),
                                signature_valid=True)
    created_at[event.id] = created
# duplicate deliveries Shopify sends on timeouts
for n in (3, 3, 11, 22):
    Event._ingest(shop, service._envelope('orders/create', payloads[n - 1], 'wh-demo-%s' % n), signature_valid=True)
# a refund
refund = {'id': 8801, 'order_id': payloads[1]['id'], 'created_at': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'note': 'Damaged',
          'transactions': [{'kind': 'refund', 'status': 'success', 'amount': '10.00'}]}
Event._ingest(shop, service._envelope('refunds/create', refund, 'wh-demo-refund'), signature_valid=True)
# Shopify unreachable for two late updates: they wait in the retry queue
late = [Event._ingest(shop, service._envelope('orders/updated', dict(payloads[i], updated_at=now.strftime('%Y-%m-%dT%H:%M:%SZ')),
                                                'wh-demo-late-%s' % i), signature_valid=True)[0] for i in (4, 9)]


def flaky_process(self, transaction, payload, replay=False):
    if transaction.event_type == 'orders/updated':
        raise IctError("The provider could not be reached (ConnectTimeout).", NETWORK)
    return real_process(self, transaction, payload, replay)


real_process = ShopifyService.process
with patch.object(ShopifyService, 'process', flaky_process):
    env['ict.retry.job']._process_due_jobs(limit=500)

# ---------------------------------------------------------------- Stripe
intents = []
for n in range(1, 13):
    amount = random.choice([1500, 2900, 4900, 9900, 12000])
    reference = 'DEMO-PAY-%03d' % n
    intents.append({'id': 'pi_demo_%03d' % n, 'object': 'payment_intent', 'amount': amount, 'amount_received': amount,
                    'currency': company.currency_id.name.lower(), 'status': 'succeeded', 'description': reference,
                    'metadata': {}, 'created': int((now - timedelta(hours=random.randint(1, 150))).timestamp()),
                    'livemode': False,
                    'latest_charge': {'id': 'ch_demo_%03d' % n, 'balance_transaction': {
                        'id': 'txn_demo_%03d' % n, 'fee': int(amount * 0.029 + 30), 'net': amount - int(amount * 0.029 + 30),
                        'currency': company.currency_id.name.lower()}}})
partner = env['res.partner'].search([], limit=1)
method = provider.payment_method_ids[:1] or \
    env['payment.method'].create({'name': 'Demo card', 'code': 'demo_card', 'provider_id': provider.id})
for pi in intents[:10]:  # Odoo knows 10 of the 12 payments; one with a different amount
    amount = pi['amount'] / 100.0 + (5.0 if pi['id'] == 'pi_demo_004' else 0.0)
    env['payment.transaction'].create({'provider_id': provider.id, 'payment_method_id': method.id, 'amount': amount,
                                       'currency_id': company.currency_id.id, 'partner_id': partner.id,
                                       'reference': pi['description'], 'provider_reference': pi['id'], 'state': 'done'})
by_id = {pi['id']: pi for pi in intents}


def stripe_api(self, method, path, params=None, data=None):
    if path.startswith('/payment_intents/'):
        pi = by_id.get(path.rsplit('/', 1)[1])
        if pi['id'] == 'pi_demo_012':
            raise IctError("stripe answered HTTP 401: Invalid API Key provided", AUTHENTICATION, http_status=401)
        return pi
    if path == '/payment_intents':
        return {'data': intents, 'has_more': False}
    if path == '/refunds':
        return {'data': [], 'has_more': False}
    raise IctError("not mocked", NETWORK)


stripe_service = stripe._get_service()
for pi in intents:
    evt = {'id': 'evt_demo_%s' % pi['id'][-3:], 'type': 'payment_intent.succeeded', 'livemode': False,
           'data': {'object': pi}}
    Event._ingest(stripe, stripe_service._envelope(evt), raw_body=json.dumps(evt), signature_valid=True)
with patch.object(StripeService, 'api', stripe_api):
    env['ict.retry.job']._process_due_jobs(limit=500)
    rec = env['ict.reconciliation'].create({'integration_id': stripe.id, 'date_from': now - timedelta(days=7),
                                            'date_to': now + timedelta(minutes=5)})
    rec.action_run()

# ---------------------------------------------------------------- Shopify reconciliation
imported = env['sale.order'].search([('vax_ict_integration_id', '=', shop.id)])
external = []
for order in imported:
    external.append({'key': order.vax_shopify_order_id, 'secondary_key': order.vax_shopify_order_name,
                     'amount': order.amount_total, 'currency': order.currency_id.name, 'status': 'open',
                     'date': order.vax_shopify_created_at,
                     'values': {'financial_status': order.vax_shopify_financial_status,
                                'refunded': '%.2f' % order.vax_shopify_refunded_amount}})
external[0]['amount'] += 7.5                       # amount changed in Shopify
external[1]['status'] = 'cancelled'                # cancelled in Shopify only
external[2]['values']['financial_status'] = 'refunded'
external.append({'key': '999999', 'secondary_key': '#9999', 'amount': 64.0, 'currency': company.currency_id.name,
                 'status': 'open', 'date': now, 'values': {'financial_status': 'paid', 'refunded': '0.00'}})
with patch.object(ShopifyService, 'fetch_external_records', lambda self, a, b: external):
    run = env['ict.reconciliation'].create({'integration_id': shop.id, 'date_from': now - timedelta(days=7),
                                            'date_to': now + timedelta(minutes=5)})
    run.action_run()
line = run.line_ids.filtered(lambda l: l.discrepancy_type == 'field_mismatch')[:1]
if line:
    line._decide('resolved', 'Refund recorded in Odoo by finance')

# ---------------------------------------------------------------- spread over time, health, extras
env.flush_all()
for event_id, created in created_at.items():
    tx = Event.browse(event_id).transaction_id
    env.cr.execute("UPDATE ict_event SET received_at = %s WHERE id = %s", [created, event_id])
    if tx:
        env.cr.execute("UPDATE ict_transaction SET create_date = %s, last_attempt_at = %s WHERE id = %s",
                       [created, created, tx.id])
env.cr.execute("UPDATE ict_integration SET webhook_rejected_count = 3, last_rejected_at = %s WHERE id = %s",
               [now - timedelta(hours=5), shop.id])
env.invalidate_all()
shop._update_health()
stripe._update_health()
incident = env['ict.incident'].search([('integration_id', '=', shop.id)], limit=1)
if incident:
    incident.write({'root_cause': 'Three Shopify products have SKUs that do not exist in Odoo yet.'})
    incident.action_investigate()
env.cr.commit()
print("Demo data loaded: %s transactions, %s incidents, %s reconciliation runs" % (
    env['ict.transaction'].search_count([]), env['ict.incident'].search_count([]),
    env['ict.reconciliation'].search_count([])))
