{
    'name': "Stripe Connector – Control Tower",
    'version': '18.0.1.0.3',
    'category': 'Productivity/Integrations',
    'summary': "Stripe payment, refund, dispute and payout monitoring and reconciliation",
    'description': """
Stripe connector for Integration Control Tower
==============================================

* Restricted API key and webhook signing secret, encrypted at rest
* Webhook signature verified on the exact raw body, with a timestamp tolerance
* Payment intents, refunds, disputes and payouts stored as separate records
  with gross, fee, net and currency (from the balance transaction)
* Matching to Odoo payment transactions by provider reference or payment
  reference; nothing is posted to accounting
* Backfill from Stripe's event list (deduplicated with webhooks)
* Reconciliation of payment intents and refunds against Odoo payment
  transactions: existence, amount, currency and status
""",
    'author': "Muhammad Shahzeb",
    'maintainer': "Muhammad Shahzeb",
    'support': "shahzebvaxeer5616@gmail.com",
    'license': 'OPL-1',
    'depends': ['vax_ict_core', 'account', 'payment'],
    'data': [
        'security/ir.model.access.csv',
        'security/vax_ict_stripe_security.xml',
        'data/ict_connector_data.xml',
        'views/stripe_object_views.xml',
        'views/ict_integration_views.xml',
    ],
    'price': 50.0,
    'currency': 'USD',
    'images': ['static/description/cover.gif', 'static/description/cover.png'],
    'installable': True,
    'application': False,
}
