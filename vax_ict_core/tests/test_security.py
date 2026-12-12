from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import IctCommon


@tagged('post_install', '-at_install', 'vax_ict')
class TestSecurity(IctCommon):

    def test_groups_hierarchy(self):
        self.assertTrue(self.admin.has_group('vax_ict_core.group_ict_manager'))
        self.assertTrue(self.manager.has_group('vax_ict_core.group_ict_operator'))
        self.assertTrue(self.operator.has_group('vax_ict_core.group_ict_viewer'))
        self.assertFalse(self.operator.has_group('vax_ict_core.group_ict_manager'))

    def test_role_access(self):
        Integration = self.env['ict.integration']
        vals = {'name': 'X', 'connector_id': self.connector.id}
        with self.assertRaises(AccessError):
            Integration.with_user(self.viewer).create(vals)
        with self.assertRaises(AccessError):
            Integration.with_user(self.operator).create(vals)
        Integration.with_user(self.manager).create(vals)
        with self.assertRaises(AccessError):
            self.integration.with_user(self.manager).unlink()
        # viewers read but cannot write
        self.integration.with_user(self.viewer).read(['name', 'health'])
        with self.assertRaises(AccessError):
            self.integration.with_user(self.viewer).write({'name': 'Y'})
        # retry needs the operator group
        tx = self.ingest()[0].transaction_id
        tx.status = 'dead'
        with self.assertRaises(UserError):
            tx.with_user(self.viewer)._request_recovery('retry', 'because')

    def test_credentials_never_exposed(self):
        cred = self.integration.credential_ids.filtered(lambda c: c.key == 'api_key')
        self.assertTrue(cred.is_set)
        self.assertNotIn('good-key', self.env['ict.credential'].sudo().browse(cred.id).ciphertext)
        self.assertEqual(self.integration._get_credential('api_key'), 'good-key')
        # managers see that a credential is set, never the ciphertext
        data = cred.with_user(self.manager).read(['is_set', 'fingerprint'])[0]
        self.assertTrue(data['is_set'])
        with self.assertRaises(AccessError):
            cred.with_user(self.manager).read(['ciphertext'])
        with self.assertRaises(AccessError):
            cred.with_user(self.operator).read(['is_set'])
        # audit has the fingerprint, not the value
        logs = self.env['ict.audit.log'].search([('integration_id', '=', self.integration.id),
                                                 ('action', '=', 'credential')])
        self.assertTrue(logs)
        self.assertFalse(any('good-key' in (log.safe_change_summary or '') for log in logs))

    def test_live_credentials_need_admin(self):
        live = self.env['ict.integration'].create({'name': 'Live', 'connector_id': self.connector.id,
                                                   'environment': 'live'})
        with self.assertRaises(AccessError):
            live.with_user(self.manager)._set_credential('api_key', 'k')
        live.with_user(self.admin)._set_credential('api_key', 'k')
        test = self.env['ict.integration'].create({'name': 'Test', 'connector_id': self.connector.id})
        test.with_user(self.manager)._set_credential('api_key', 'k')

    def test_audit_is_append_only(self):
        log = self.env['ict.audit.log'].search([], limit=1)
        self.assertTrue(log)
        for user in (self.admin, self.env.user):
            with self.assertRaises(AccessError):
                log.with_user(user).write({'safe_change_summary': 'x'})
            with self.assertRaises(AccessError):
                log.with_user(user).unlink()
        with self.assertRaises(AccessError):
            self.env['ict.audit.log'].with_user(self.admin).create({'action': 'create', 'company_id': self.company_a.id})

    def test_company_isolation(self):
        other = self.env['ict.integration'].create({
            'name': 'B integration', 'connector_id': self.connector.id, 'company_id': self.company_b.id})
        other._set_credential('api_key', 'k')
        other._set_credential('webhook_secret', 's')
        other.action_activate()
        event_b, _created = self.ingest('evt_b', 'obj_b', integration=other)
        tx_b = event_b.transaction_id
        manager_a = self.manager
        Integration = self.env['ict.integration'].with_user(manager_a)
        self.assertNotIn(other, Integration.search([]))
        for record in (other, event_b, tx_b, tx_b.job_ids):
            with self.assertRaises(AccessError):
                record.with_user(manager_a).read(['id'])
        # and the reverse
        with self.assertRaises(AccessError):
            self.integration.with_user(self.user_b).read(['name'])
        # dashboard counts only allowed companies
        data = self.env['ict.dashboard'].with_user(manager_a).get_dashboard_data('24h')
        self.assertNotIn(other.id, [i['id'] for i in data['integrations']])

    def test_connection_test_and_activation(self):
        action = self.integration.action_test_connection()
        self.assertEqual(action['params']['type'], 'success')
        self.assertTrue(self.integration.last_connection_test_ok)
        self.integration._set_credential('api_key', 'bad')
        action = self.integration.action_test_connection()
        self.assertEqual(action['params']['type'], 'danger')
        self.assertNotIn('bad', action['params']['message'])
        fresh = self.env['ict.integration'].create({'name': 'New', 'connector_id': self.connector.id})
        with self.assertRaises(UserError):
            fresh.action_activate()  # credentials missing
        fresh.action_archive() if hasattr(fresh, 'action_archive') else fresh.write({'active': False})
        self.assertTrue(self.env['ict.audit.log'].search([('integration_id', '=', fresh.id), ('action', '=', 'archive')]))
