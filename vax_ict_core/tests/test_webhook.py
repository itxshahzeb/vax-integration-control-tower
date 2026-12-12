import json

from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger
from odoo.tools import config

from .common import TEST_KEY, sign


@tagged('post_install', '-at_install', 'vax_ict')
class TestWebhook(HttpCase):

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
        connector = cls.env['ict.connector'].create({'name': 'Test provider', 'technical_key': 'ict_test'})
        cls.integration = cls.env['ict.integration'].create({'name': 'Hook', 'connector_id': connector.id,
                                                             'webhook_max_bytes': 2048})
        cls.integration._set_credential('api_key', 'k')
        cls.integration._set_credential('webhook_secret', 'hook-secret')
        cls.integration.action_activate()
        cls.url = '/ict/webhook/%s' % cls.integration.sudo().webhook_token

    def post(self, body, signature=None, url=None):
        headers = {'Content-Type': 'application/json'}
        if signature is not False:
            headers['X-Test-Signature'] = signature or sign('hook-secret', body)
        return self.url_open(url or self.url, data=body, headers=headers)

    def body(self, event_id='evt_h1'):
        return json.dumps({'id': event_id, 'type': 'thing.created', 'object': {'id': 'o1'}}).encode()

    def test_valid_then_duplicate(self):
        response = self.post(self.body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'received': True, 'duplicate': False})
        event = self.env['ict.event'].search([('provider_event_id', '=', 'evt_h1')])
        self.assertTrue(event.signature_valid)
        self.assertEqual(event.transaction_id.job_ids.state, 'pending', "persisted and queued, not processed inline")
        self.assertTrue(self.integration.webhook_verified)
        response = self.post(self.body())
        self.assertEqual(response.json(), {'received': True, 'duplicate': True})
        event.invalidate_recordset()
        self.assertEqual(event.duplicate_count, 1)
        self.assertEqual(self.env['ict.transaction'].search_count([('integration_id', '=', self.integration.id)]), 1)

    @mute_logger('odoo.addons.vax_ict_core.models.ict_event')
    def test_rejections(self):
        self.assertEqual(self.post(self.body('evt_bad'), signature='0' * 64).status_code, 401)
        self.assertEqual(self.post(self.body('evt_none'), signature=False).status_code, 401)
        self.assertFalse(self.env['ict.event'].search([('provider_event_id', 'in', ('evt_bad', 'evt_none'))]))
        self.integration.invalidate_recordset()
        self.assertEqual(self.integration.webhook_rejected_count, 2)
        big = json.dumps({'id': 'evt_big', 'type': 'thing.created', 'object': {'id': 'x' * 4000}}).encode()
        self.assertEqual(self.post(big).status_code, 413)
        self.assertEqual(self.post(self.body(), url='/ict/webhook/not-a-token').status_code, 404)
        response = self.url_open(self.url)  # GET
        self.assertIn(response.status_code, (404, 405))
