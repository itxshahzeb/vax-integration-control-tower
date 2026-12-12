import json

from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tools import config, mute_logger

from odoo.addons.vax_ict_core.services.errors import VALIDATION, IctError

from .common import TEST_KEY, FakeService


@tagged('post_install', '-at_install', 'vax_ict')
class TestDashboardUi(HttpCase):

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
        cls.company = cls.env['res.company'].create({'name': 'ICT UI company'})
        cls.user = new_test_user(cls.env, login='ict_ui', groups='base.group_user,vax_ict_core.group_ict_manager',
                                 company_id=cls.company.id, company_ids=[(6, 0, cls.company.ids)])

    def test_empty(self):
        self.start_tour('/odoo/action-vax_ict_core.ict_dashboard_action', 'vax_ict_dashboard_empty_tour',
                        login='ict_ui')

    @mute_logger('odoo.addons.vax_ict_core.models.ict_transaction')
    def test_dashboard(self):
        connector = self.env['ict.connector'].create({'name': 'Test provider', 'technical_key': 'ict_test'})
        integration = self.env['ict.integration'].create({'name': 'UI', 'connector_id': connector.id,
                                                          'company_id': self.company.id})
        integration._set_credential('api_key', 'k')
        integration._set_credential('webhook_secret', 's')
        integration.action_activate()
        for n in (1, 2):
            payload = {'id': 'evt_%s' % n, 'type': 'thing.created', 'object': {'id': 'o%s' % n}}
            self.env['ict.event']._ingest(integration, {
                'provider_event_id': payload['id'], 'event_type': 'thing.created', 'external_id': 'o%s' % n,
                'payload': payload}, raw_body=json.dumps(payload), signature_valid=True)
        FakeService.outcomes = [IctError("bad", VALIDATION)]
        self.env['ict.retry.job']._process_due_jobs()
        self.start_tour('/odoo/action-vax_ict_core.ict_dashboard_action', 'vax_ict_dashboard_tour', login='ict_ui')
