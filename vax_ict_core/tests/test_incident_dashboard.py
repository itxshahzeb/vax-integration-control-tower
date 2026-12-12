from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from odoo.addons.vax_ict_core.services.errors import VALIDATION, IctError

from .common import FakeService, IctCommon


@tagged('post_install', '-at_install', 'vax_ict')
class TestIncidents(IctCommon):

    def test_lifecycle(self):
        incident, created = self.env['ict.incident']._raise(self.integration, 'k1', 'Broken', severity='low')
        self.assertTrue(created)
        self.assertEqual(incident.state, 'assigned', "owner set from the integration")
        again, created = self.env['ict.incident']._raise(self.integration, 'k1', 'Broken', severity='high')
        self.assertFalse(created)
        self.assertEqual(again, incident)
        self.assertEqual(incident.occurrence_count, 2)
        self.assertEqual(incident.severity, 'high', "severity escalates")
        incident.action_investigate()
        with self.assertRaises(UserError):
            incident.action_resolve()
        incident.resolution_summary = 'Rotated the token'
        incident.action_resolve()
        self.assertEqual(incident.state, 'resolved')
        self.assertGreaterEqual(incident.resolution_hours, 0)
        incident.action_close()
        self.assertTrue(incident.note_ids.filtered(lambda n: n.note_type == 'resolution'))
        self.assertTrue(self.env['ict.audit.log'].search([('action', '=', 'incident'), ('record_id', '=', incident.id)]))
        # a new occurrence after closing opens a new incident
        _new, created = self.env['ict.incident']._raise(self.integration, 'k1', 'Broken again')
        self.assertTrue(created)

    def test_health_incidents_escalate_not_duplicate(self):
        Rule = self.env['ict.alert.rule']
        degraded = Rule._trigger('failure_rate', self.integration, 'Store is Degraded', value=50,
                                 default_severity='high')
        down = Rule._trigger('health_down', self.integration, 'Store is Down', default_severity='critical')
        self.assertEqual(degraded, down)
        self.assertEqual(down.severity, 'critical')
        self.assertEqual(down.title, 'Store is Down')
        self.assertEqual(down.occurrence_count, 2)

    def test_auth_failures_share_one_incident(self):
        Rule = self.env['ict.alert.rule']
        a = Rule._trigger('auth_failure', self.integration, 'Token rejected', default_severity='high')
        b = Rule._trigger('auth_failure', self.integration, 'Backfill failed', default_severity='high',
                          dedup_suffix='run')
        self.assertEqual(a, b)

    def test_operator_edits_own_or_unassigned(self):
        mine = self.env['ict.incident'].create({'title': 'Mine', 'integration_id': self.integration.id,
                                                'owner_id': self.operator.id})
        theirs = self.env['ict.incident'].create({'title': 'Theirs', 'integration_id': self.integration.id,
                                                  'owner_id': self.manager.id})
        free = self.env['ict.incident'].create({'title': 'Free', 'integration_id': self.integration.id})
        mine.with_user(self.operator).write({'root_cause': 'x'})
        free.with_user(self.operator).action_assign_to_me()
        self.assertEqual(free.owner_id, self.operator)
        with self.assertRaises(AccessError):
            theirs.with_user(self.operator).write({'root_cause': 'x'})
        theirs.with_user(self.manager).write({'root_cause': 'y'})
        with self.assertRaises(UserError):
            mine.with_user(self.operator).action_ignore()

    def test_alert_rule_threshold_and_email(self):
        rule = self.env.ref('vax_ict_core.alert_rule_dead_letter')
        rule.write({'notification_policy': 'both', 'recipient_ids': [(6, 0, self.manager.ids)]})
        FakeService.outcomes = [IctError("bad", VALIDATION)]
        tx = self.ingest()[0].transaction_id
        self.run_jobs()
        incident = tx.incident_ids
        logs = self.env['ict.alert.log'].search([('incident_id', '=', incident.id)])
        self.assertEqual(set(logs.mapped('channel')), {'email', 'activity'})
        self.assertIn(self.manager.partner_id, incident.message_ids.partner_ids)
        # integration rule overrides the global one; below threshold → nothing
        self.env['ict.alert.rule'].create({'name': 'Many diffs', 'trigger_type': 'discrepancy_threshold',
                                           'integration_id': self.integration.id, 'threshold': 50})
        self.assertIsNone(self.env['ict.alert.rule']._trigger('discrepancy_threshold', self.integration, 'x', value=3))


@tagged('post_install', '-at_install', 'vax_ict')
class TestDashboard(IctCommon):

    def test_data(self):
        FakeService.outcomes = [IctError("bad", VALIDATION)]
        self.ingest('e1', 'o1')
        self.ingest('e2', 'o2')
        self.ingest('e2', 'o2')  # duplicate
        self.run_jobs()
        data = self.env['ict.dashboard'].with_user(self.viewer).get_dashboard_data('24h')
        k = data['kpis']
        self.assertFalse(data['empty'])
        self.assertEqual(k['events'], 2)
        self.assertEqual(k['events_duplicate'], 1)
        self.assertEqual(k['transactions'], 2)
        self.assertEqual(k['tx_success'], 1)
        self.assertEqual(k['tx_failed'], 1)
        self.assertEqual(k['success_rate'], 50.0)
        self.assertEqual(k['open_incidents'], 1)
        self.assertEqual(len(data['failures']), 1)
        self.assertEqual(sum(data['trend']['success']), 1)
        self.assertEqual(sum(data['trend']['failed']), 1)
        for period in ('7d', '30d', 'bogus'):
            data = self.env['ict.dashboard'].get_dashboard_data(period)
            self.assertEqual(sum(data['trend']['success']) + sum(data['trend']['failed']), 2)
        scoped = self.env['ict.dashboard'].get_dashboard_data('24h', integration_id=self.integration.id)
        self.assertEqual(scoped['kpis']['transactions'], 2)

    def test_empty_state(self):
        data = self.env['ict.dashboard'].with_user(self.user_b).get_dashboard_data('24h')
        self.assertTrue(data['empty'])
        self.assertEqual(data['kpis']['transactions'], 0)
        self.assertIsNone(data['kpis']['success_rate'])
