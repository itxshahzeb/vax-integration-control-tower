{
    'name': "Integration Control Tower",
    'version': '19.0.1.0.2',
    'category': 'Productivity/Integrations',
    'summary': "Monitor, reconcile and recover every critical integration in Odoo",
    'description': """
Integration Control Tower
=========================

One place to watch external integrations:

* Integration registry with encrypted credentials and connection tests
* Signed, deduplicated webhook ingestion stored before acknowledgement
* Transactions with every processing attempt, error category and duration
* Database-backed job queue: bounded exponential backoff with jitter,
  stale-lock recovery, dead-letter
* Manual retry and replay with permission, confirmation and reason
* Reconciliation of provider records against Odoo records
* Incidents with severity, owner, deduplication and notifications
* Append-only audit log, retention and payload redaction
* Multi-company isolation and four security roles

Connectors are separate addons (Shopify, Stripe).
""",
    'author': "Muhammad Shahzeb",
    'maintainer': "Muhammad Shahzeb",
    'support': "shahzebvaxeer5616@gmail.com",
    'license': 'OPL-1',
    'depends': ['base', 'mail', 'web'],
    'external_dependencies': {'python': ['cryptography', 'requests']},
    'data': [
        'security/vax_ict_security.xml',
        'security/ir.model.access.csv',
        'data/ir_cron_data.xml',
        'data/ict_alert_rule_data.xml',
        'views/ict_connector_views.xml',
        'views/ict_integration_views.xml',
        'views/ict_event_views.xml',
        'views/ict_transaction_views.xml',
        'views/ict_retry_job_views.xml',
        'views/ict_reconciliation_views.xml',
        'views/ict_incident_views.xml',
        'views/ict_audit_log_views.xml',
        'views/ict_alert_views.xml',
        'views/ict_sync_schedule_views.xml',
        'views/res_config_settings_views.xml',
        'wizard/ict_credential_wizard_views.xml',
        'wizard/ict_recovery_wizard_views.xml',
        'wizard/ict_discrepancy_wizard_views.xml',
        'views/ict_dashboard_views.xml',
        'views/ict_menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'vax_ict_core/static/src/dashboard/*',
        ],
        'web.assets_tests': [
            'vax_ict_core/static/tests/tours/*',
        ],
    },
    'price': 29.0,
    'currency': 'USD',
    'images': ['static/description/cover.gif', 'static/description/cover.png'],
    'installable': True,
    'application': True,
}
