import hashlib
import hmac
import json

import requests

from cryptography.fernet import Fernet

from odoo.tests import new_test_user
from odoo.tests.common import TransactionCase
from odoo.tools import config

from odoo.addons.vax_ict_core.services import crypto
from odoo.addons.vax_ict_core.services.base import ConnectorService
from odoo.addons.vax_ict_core.services.errors import AUTHENTICATION, IctError
from odoo.addons.vax_ict_core.services.registry import register

TEST_KEY = Fernet.generate_key().decode()


@register('ict_test')
class FakeService(ConnectorService):
    """In-memory connector used by the core tests. No network."""
    credential_keys = [('api_key', "API key", ""), ('webhook_secret', "Webhook secret", "")]
    handled_event_types = {'thing.created', 'thing.updated'}
    #: queue of outcomes for process(): an exception instance to raise, or None for success
    outcomes = []
    external = []
    odoo = []
    calls = []

    def test_connection(self):
        if self.credential('api_key') == 'bad':
            raise IctError("Key rejected", AUTHENTICATION, http_status=401)
        return "Connected to the test provider"

    def verify_webhook(self, headers, raw_body):
        secret = self.integration._get_credential('webhook_secret')
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, headers.get('x-test-signature', '')):
            raise IctError("bad signature", AUTHENTICATION)

    def parse_webhook(self, headers, raw_body):
        payload = json.loads(raw_body)
        return {'provider_event_id': payload['id'], 'event_type': payload['type'],
                'external_id': payload['object']['id'], 'external_reference': payload['object'].get('ref'),
                'payload': payload}

    def fetch_payload(self, transaction):
        return {'id': 'refetched', 'type': transaction.event_type, 'object': {'id': transaction.external_id}}

    def process(self, transaction, payload, replay=False):
        FakeService.calls.append((transaction.id, replay))
        outcome = FakeService.outcomes.pop(0) if FakeService.outcomes else None
        if outcome:
            raise outcome
        Link = self.env['ict.record.link']
        external_id = payload['object']['id']
        _link, partner = Link._find(self.integration, 'thing', external_id)
        if not partner:
            partner = self.env['res.partner'].sudo().create({'name': 'Thing %s' % external_id})
        Link._link(self.integration, 'thing', external_id, partner)
        return {'odoo_model': 'res.partner', 'odoo_res_id': partner.id, 'message': 'ok'}

    def fetch_external_records(self, date_from, date_to):
        return list(FakeService.external)

    def fetch_odoo_records(self, date_from, date_to):
        return list(FakeService.odoo)


def fake_response(payload, status=200, headers=None):
    """A requests.Response for mocking provider APIs."""
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response.headers.update(headers or {})
    return response


def sign(secret, body):
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class IctCommon(TransactionCase):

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
        assert crypto.is_configured()

        cls.company_a = cls.env.company
        cls.company_b = cls.env['res.company'].create({'name': 'ICT Company B'})
        cls.connector = cls.env['ict.connector'].create({'name': 'Test provider', 'technical_key': 'ict_test'})
        cls.integration = cls.env['ict.integration'].create({
            'name': 'Test integration', 'connector_id': cls.connector.id, 'company_id': cls.company_a.id,
            'environment': 'test', 'backoff_base': 10, 'backoff_max': 100, 'retry_limit': 3,
        })
        cls.integration._set_credential('api_key', 'good-key')
        cls.integration._set_credential('webhook_secret', 'whsec_test_secret')
        cls.integration.action_activate()

        def user(login, group, companies=None):
            companies = companies or cls.company_a
            return new_test_user(cls.env, login=login, groups='base.group_user,%s' % group,
                                 company_id=companies[0].id, company_ids=[(6, 0, companies.ids)])
        cls.viewer = user('ict_viewer', 'vax_ict_core.group_ict_viewer')
        cls.operator = user('ict_operator', 'vax_ict_core.group_ict_operator')
        cls.manager = user('ict_manager', 'vax_ict_core.group_ict_manager')
        cls.admin = user('ict_admin', 'vax_ict_core.group_ict_admin')
        cls.user_b = user('ict_manager_b', 'vax_ict_core.group_ict_manager', cls.company_b)

    def setUp(self):
        super().setUp()
        FakeService.outcomes = []
        FakeService.external = []
        FakeService.odoo = []
        FakeService.calls = []

    def ingest(self, event_id='evt_1', obj_id='obj_1', event_type='thing.created', integration=None):
        integration = integration or self.integration
        payload = {'id': event_id, 'type': event_type, 'object': {'id': obj_id, 'ref': 'REF-%s' % obj_id,
                                                                   'email': 'buyer@example.com'}}
        return self.env['ict.event']._ingest(integration, {
            'provider_event_id': event_id, 'event_type': event_type, 'external_id': obj_id,
            'external_reference': 'REF-%s' % obj_id, 'payload': payload}, raw_body=json.dumps(payload),
            signature_valid=True)

    def run_jobs(self):
        return self.env['ict.retry.job']._process_due_jobs()

    def make_due(self, tx):
        tx.job_ids.filtered(lambda j: j.state == 'pending').write({'scheduled_at': '2000-01-01 00:00:00'})
