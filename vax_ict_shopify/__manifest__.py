{
    'name': "Shopify Connector – Control Tower",
    'version': '17.0.1.0.2',
    'category': 'Productivity/Integrations',
    'summary': "Shopify orders and refunds into Odoo, monitored and reconciled by the Control Tower",
    'description': """
Shopify connector for Integration Control Tower
===============================================

* Admin API (GraphQL, pinned version) with an access token
* Signed webhooks (X-Shopify-Hmac-Sha256) for orders and refunds
* Idempotent order import: customers, products by SKU, shipping, taxes and
  discounts; no duplicate order on retry or replay
* Refunds recorded against the imported order
* Cancellation policy and conflict policy for orders edited in Odoo
* Scheduled backfill of missed orders
* Reconciliation: order existence, total, currency, cancellation, financial
  status and refunded amount
""",
    'author': "Muhammad Shahzeb",
    'maintainer': "Muhammad Shahzeb",
    'support': "shahzebvaxeer5616@gmail.com",
    'license': 'OPL-1',
    'depends': ['vax_ict_core', 'sale_management', 'product'],
    'data': [
        'security/ir.model.access.csv',
        'security/vax_ict_shopify_security.xml',
        'data/ict_connector_data.xml',
        'views/ict_integration_views.xml',
        'views/sale_order_views.xml',
    ],
    'price': 70.0,
    'currency': 'USD',
    'images': ['static/description/cover.gif', 'static/description/cover.png'],
    'installable': True,
    'application': False,
}
