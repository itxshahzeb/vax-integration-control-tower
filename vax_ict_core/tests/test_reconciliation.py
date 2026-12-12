from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.vax_ict_core.services import reconcile as engine

from .common import FakeService, IctCommon


def ext(key, amount=10.0, currency='USD', status='done', secondary=None, **values):
    return {'key': key, 'secondary_key': secondary, 'amount': amount, 'currency': currency, 'status': status,
            'values': values}


def odoo(key, amount=10.0, currency='USD', status='done', secondary=None, res_id=1, **values):
    return dict(ext(key, amount, currency, status, secondary, **values), odoo_model='res.partner',
                odoo_res_id=res_id, name='Rec %s' % key)


@tagged('post_install', '-at_install', 'vax_ict')
class TestReconcileEngine(IctCommon):

    def types(self, results):
        return sorted(r['type'] for r in results)

    def test_classifications(self):
        external = [ext('a'), ext('b', 12.0), ext('c', currency='EUR'), ext('d', status='failed'), ext('e'),
                    ext('dup'), ext('dup'), ext(None, secondary='REF-9'), ext('f', note='x')]
        odoo_side = [odoo('a'), odoo('b'), odoo('c'), odoo('d'), odoo('z'), odoo('dup'), odoo(False, secondary='REF-9'),
                     odoo('f', note='y')]
        results = engine.reconcile(external, odoo_side, compare_fields=['note'])
        by_key = {}
        for r in results:
            key = (r['external'] or r['odoo']).get('key') or (r['external'] or r['odoo']).get('secondary_key')
            by_key.setdefault(key, []).append(r['type'])
        self.assertEqual(by_key['a'], [engine.MATCHED])
        self.assertEqual(by_key['b'], [engine.AMOUNT_MISMATCH])
        self.assertEqual(by_key['c'], [engine.CURRENCY_MISMATCH])
        self.assertEqual(by_key['d'], [engine.STATUS_MISMATCH])
        self.assertEqual(by_key['e'], [engine.MISSING_IN_ODOO])
        self.assertEqual(by_key['z'], [engine.MISSING_IN_PROVIDER])
        self.assertEqual(sorted(by_key['dup']), [engine.DUPLICATE, engine.MATCHED])
        self.assertEqual(by_key['REF-9'], [engine.MATCHED], "secondary key match")
        self.assertEqual(by_key['f'], [engine.FIELD_MISMATCH])
        b = next(r for r in results if (r['external'] or {}).get('key') == 'b')
        self.assertAlmostEqual(b['difference_amount'], 2.0)

    def test_tolerance(self):
        results = engine.reconcile([ext('a', 10.001)], [odoo('a', 10.0)])
        self.assertEqual(results[0]['type'], engine.MATCHED)

    def test_run_and_decisions(self):
        FakeService.external = [ext('a'), ext('b', 12.0), ext('e')]
        FakeService.odoo = [odoo('a'), odoo('b'), odoo('z')]
        now = fields.Datetime.now()
        run = self.env['ict.reconciliation'].with_user(self.manager).create({
            'integration_id': self.integration.id, 'date_from': now - timedelta(days=1), 'date_to': now})
        run.action_run()
        self.assertEqual(run.state, 'done')
        self.assertEqual((run.source_count, run.odoo_count, run.matched_count, run.discrepancy_count), (3, 3, 1, 3))
        self.assertEqual(run.open_count, 3)
        self.assertAlmostEqual(run.match_rate, 25.0)
        self.assertTrue(self.env['ict.incident'].search([('reconciliation_id', '=', run.id)]),
                        "differences above the threshold open an incident")
        line = run.line_ids.filtered(lambda l: l.discrepancy_type == 'amount_mismatch')
        self.assertEqual(line.currency_id.name, 'USD')
        with self.assertRaises(UserError):
            line.with_user(self.operator)._decide('resolved', ' ')
        with self.assertRaises(UserError):
            line.with_user(self.viewer)._decide('resolved', 'fixed')
        wizard = self.env['ict.discrepancy.wizard'].with_user(self.operator).create({
            'line_ids': [(6, 0, line.ids)], 'decision': 'resolved', 'note': 'Corrected the Odoo order'})
        wizard.action_confirm()
        self.assertEqual(line.state, 'resolved')
        self.assertEqual(line.decided_by_id, self.operator)
        self.assertEqual(run.open_count, 2)
        self.assertTrue(self.env['ict.audit.log'].search([('action', '=', 'discrepancy'), ('record_id', '=', line.id)]))
        with self.assertRaises(UserError):
            line.with_user(self.operator)._decide('ignored', 'twice')

    @mute_logger('odoo.addons.vax_ict_core.models.ict_reconciliation')
    def test_failed_run(self):
        FakeService.external = None  # list(None) raises TypeError inside the service
        now = fields.Datetime.now()
        run = self.env['ict.reconciliation'].create({
            'integration_id': self.integration.id, 'date_from': now - timedelta(days=1), 'date_to': now})
        run.action_run()
        self.assertEqual(run.state, 'failed')
        self.assertTrue(run.error_message)
