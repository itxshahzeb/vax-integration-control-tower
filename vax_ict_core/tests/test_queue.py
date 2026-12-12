from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.vax_ict_core.services.errors import (AUTHENTICATION, NETWORK, RATE_LIMIT, VALIDATION, IctError)

from .common import FakeService, IctCommon


@tagged('post_install', '-at_install', 'vax_ict')
class TestQueue(IctCommon):

    def test_ingest_success(self):
        event, created = self.ingest()
        self.assertTrue(created)
        tx = event.transaction_id
        self.assertEqual(event.state, 'queued')
        self.assertTrue(event.sudo().raw_payload)
        self.assertNotIn('buyer@example.com', event.sanitized_payload)
        self.assertEqual(tx.status, 'pending')
        self.assertEqual(len(tx.job_ids), 1)
        self.assertEqual(self.run_jobs(), 1)
        self.assertEqual(tx.status, 'success')
        self.assertEqual(tx.attempt_count, 1)
        self.assertEqual(tx.odoo_model, 'res.partner')
        self.assertEqual(tx.attempt_ids.outcome, 'success')
        self.assertEqual(event.state, 'processed')
        self.assertFalse(event.sudo().raw_payload, "raw payload is wiped once processed by default")
        self.assertTrue(self.integration.last_success_at)

    def test_duplicate_delivery(self):
        event, created = self.ingest()
        again, created_again = self.ingest()
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(event, again)
        self.assertEqual(event.duplicate_count, 1)
        self.assertEqual(self.env['ict.transaction'].search_count([('integration_id', '=', self.integration.id)]), 1)
        self.assertEqual(self.run_jobs(), 1)

    def test_unhandled_event_ignored(self):
        event, _created = self.ingest(event_type='thing.deleted')
        self.assertEqual(event.state, 'ignored')
        self.assertFalse(event.transaction_id)

    def test_retry_with_backoff_then_success(self):
        event, _c = self.ingest()
        tx = event.transaction_id
        FakeService.outcomes = [IctError("timeout", NETWORK)]
        before = fields.Datetime.now()
        self.run_jobs()
        self.assertEqual(tx.status, 'failed')
        self.assertEqual(tx.error_category, NETWORK)
        retry = tx.job_ids.filtered(lambda j: j.state == 'pending')
        self.assertEqual(retry.kind, 'retry')
        self.assertEqual(retry.attempt_no, 2)
        # base 10 s with jitter: between 5 and 10 s later
        self.assertGreaterEqual(retry.scheduled_at, before + timedelta(seconds=4))
        self.assertLessEqual(retry.scheduled_at, fields.Datetime.now() + timedelta(seconds=11))
        self.assertEqual(self.run_jobs(), 0, "not due yet")
        self.make_due(tx)
        self.run_jobs()
        self.assertEqual(tx.status, 'success')
        self.assertEqual(tx.attempt_count, 2)
        self.assertEqual(tx.attempt_ids.mapped('outcome'), ['success', 'failed'])

    def test_rate_limit_respects_retry_after(self):
        event, _c = self.ingest()
        FakeService.outcomes = [IctError("slow down", RATE_LIMIT, retry_after=60)]
        self.run_jobs()
        retry = event.transaction_id.job_ids.filtered(lambda j: j.state == 'pending')
        self.assertGreaterEqual(retry.scheduled_at, fields.Datetime.now() + timedelta(seconds=55))

    def test_exhausted_retries_dead_letter_and_incident(self):
        event, _c = self.ingest()
        tx = event.transaction_id
        FakeService.outcomes = [IctError("down", NETWORK)] * 3
        for _i in range(3):
            self.make_due(tx)
            self.run_jobs()
        self.assertEqual(tx.status, 'dead')
        self.assertEqual(tx.attempt_count, 3)
        self.assertEqual(event.state, 'dead')
        self.assertFalse(tx.job_ids.filtered(lambda j: j.state == 'pending'))
        incident = tx.incident_ids
        self.assertEqual(len(incident), 1)
        self.assertEqual(incident.source, 'dead_letter')
        self.assertEqual(incident.owner_id, self.integration.owner_id)
        self.assertTrue(incident.activity_ids)

    def test_validation_error_not_retried(self):
        event, _c = self.ingest()
        FakeService.outcomes = [IctError("SKU missing", VALIDATION)]
        self.run_jobs()
        tx = event.transaction_id
        self.assertEqual(tx.status, 'dead')
        self.assertEqual(tx.attempt_count, 1)

    def test_auth_failure_alerts(self):
        event, _c = self.ingest()
        FakeService.outcomes = [IctError("401", AUTHENTICATION, http_status=401)]
        self.run_jobs()
        tx = event.transaction_id
        self.assertEqual(tx.status, 'dead')
        self.assertEqual(tx.incident_ids.source, 'auth_failure')
        self.assertEqual(tx.incident_ids.severity, 'high')
        self.assertEqual(tx.attempt_ids.http_status, 401)

    @mute_logger('odoo.addons.vax_ict_core.models.ict_transaction')
    def test_unknown_errors_capped(self):
        event, _c = self.ingest()
        tx = event.transaction_id
        FakeService.outcomes = [ValueError("boom"), ValueError("boom")]
        self.run_jobs()
        self.assertEqual(tx.status, 'failed')
        self.make_due(tx)
        self.run_jobs()
        self.assertEqual(tx.status, 'dead', "unknown errors stop after 2 attempts")
        self.assertNotIn('boom', tx.safe_error_message)

    def test_dead_letter_incidents_deduplicated(self):
        FakeService.outcomes = [IctError("bad", VALIDATION), IctError("bad", VALIDATION)]
        tx1 = self.ingest('evt_1', 'obj_1')[0].transaction_id
        tx2 = self.ingest('evt_2', 'obj_2')[0].transaction_id
        self.run_jobs()
        self.assertEqual(tx1.incident_ids, tx2.incident_ids)
        self.assertEqual(tx1.incident_ids.occurrence_count, 2)

    def test_manual_retry_no_duplicate_record(self):
        event, _c = self.ingest()
        tx = event.transaction_id
        FakeService.outcomes = [IctError("bad", VALIDATION)]
        self.run_jobs()
        self.assertEqual(tx.status, 'dead')
        with self.assertRaises(UserError):
            tx.with_user(self.operator)._request_recovery('retry', '')  # reason required
        tx.with_user(self.operator)._request_recovery('retry', 'Mapped the SKU')
        self.assertEqual(tx.status, 'pending')
        self.run_jobs()
        self.assertEqual(tx.status, 'success')
        partner_id = tx.odoo_res_id
        # a retry of a successful transaction is not allowed, and a stray job is a no-op
        with self.assertRaises(UserError):
            tx.with_user(self.operator)._request_recovery('retry', 'again')
        stray = self.env['ict.retry.job']._create_for(tx, 'retry', 'stray')
        self.run_jobs()
        self.assertEqual(stray.state, 'done')
        self.assertEqual(tx.attempt_count, 2)
        self.assertTrue(self.env['ict.audit.log'].search([('action', '=', 'retry'), ('record_id', '=', tx.id)]))
        self.assertEqual(self.env['res.partner'].search_count([('name', '=', 'Thing obj_1')]), 1)
        self.assertEqual(tx.odoo_res_id, partner_id)

    def test_replay_needs_approval_for_operator(self):
        event, _c = self.ingest()
        tx = event.transaction_id
        self.run_jobs()
        jobs = tx.with_user(self.operator)._request_recovery('replay', 'Re-run after fix')
        self.assertEqual(jobs.state, 'awaiting_approval')
        self.assertEqual(self.run_jobs(), 0)
        with self.assertRaises(UserError):
            jobs.with_user(self.operator).action_approve()
        jobs.with_user(self.manager).action_approve()
        self.assertEqual(jobs.approved_by_id, self.manager)
        self.run_jobs()
        self.assertEqual(tx.status, 'success')
        self.assertEqual(FakeService.calls[-1], (tx.id, True), "processed as a replay")
        self.assertEqual(self.env['res.partner'].search_count([('name', '=', 'Thing obj_1')]), 1,
                         "replay updates, never duplicates")
        # managers replay without approval
        jobs = tx.with_user(self.manager)._request_recovery('replay', 'again')
        self.assertEqual(jobs.state, 'pending')

    def test_replay_uses_refetch_when_payload_purged(self):
        event, _c = self.ingest()
        self.run_jobs()
        self.assertFalse(event.sudo().raw_payload)
        tx = event.transaction_id
        tx.with_user(self.manager)._request_recovery('replay', 'refetch')
        self.run_jobs()
        self.assertEqual(tx.status, 'success')

    def test_stale_lock_recovery(self):
        event, _c = self.ingest()
        tx = event.transaction_id
        job = self.env['ict.retry.job']._claim_next()
        self.assertEqual(job.state, 'running')
        self.assertFalse(self.env['ict.retry.job']._claim_next(), "a claimed job is not claimed twice")
        job.locked_at = fields.Datetime.now() - timedelta(minutes=30)
        recovered = self.env['ict.retry.job']._recover_stale()
        self.assertEqual(recovered, job)
        self.assertEqual(job.state, 'pending')
        self.run_jobs()
        self.assertEqual(tx.status, 'success')

    def test_paused_integration_holds_jobs(self):
        event, _c = self.ingest()
        self.integration.action_pause()
        self.assertEqual(self.run_jobs(), 0)
        self.integration.action_activate()
        self.assertEqual(self.run_jobs(), 1)

    def test_cancel_job(self):
        event, _c = self.ingest()
        job = event.transaction_id.job_ids
        job.with_user(self.operator).action_cancel()
        self.assertEqual(job.state, 'cancelled')
        self.assertEqual(event.transaction_id.status, 'cancelled')
        self.assertTrue(event.transaction_id.is_retry_eligible)

    def test_health(self):
        self.ingest()
        self.run_jobs()
        with patch.object(FakeService, 'health_check', return_value='ok'):
            self.integration._update_health()
        self.assertEqual(self.integration.health, 'healthy')
        FakeService.outcomes = [IctError("bad", VALIDATION)] * 3
        for n in range(3):
            self.ingest('evt_f%s' % n, 'obj_f%s' % n)
        self.run_jobs()
        self.integration.last_health_check_at = fields.Datetime.now()
        self.integration._update_health()
        self.assertEqual(self.integration.health, 'degraded')
        self.assertEqual(self.integration.error_rate_24h, 75.0)
        self.assertTrue(self.env['ict.incident'].search([('source', '=', 'failure_rate'),
                                                         ('integration_id', '=', self.integration.id)]))

    def test_backfill_failure_is_reported(self):
        with patch.object(FakeService, 'backfill', side_effect=IctError("401", AUTHENTICATION)):
            action = self.integration.action_backfill()
        self.assertEqual(action['params']['type'], 'danger')
        self.assertEqual(self.integration.last_sync_state, '401')
        self.assertTrue(self.env['ict.incident'].search([('integration_id', '=', self.integration.id),
                                                         ('source', '=', 'auth_failure')]))

    def test_retention_purge(self):
        event, _c = self.ingest()
        self.run_jobs()
        old = fields.Datetime.now() - timedelta(days=400)
        self.env.cr.execute("UPDATE ict_event SET received_at = %s WHERE id = %s", [old, event.id])
        self.env.cr.execute("UPDATE ict_transaction SET create_date = %s WHERE id = %s", [old, event.transaction_id.id])
        self.env.invalidate_all()
        counts = self.integration._purge(fields.Datetime.now())
        self.assertEqual(counts['events'], 1)
        self.assertFalse(event.exists())
