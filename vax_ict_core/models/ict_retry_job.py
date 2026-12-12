import logging
import os
import socket
import uuid
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services.cron import commit_progress

_logger = logging.getLogger(__name__)

JOB_STATES = [
    ('awaiting_approval', "Awaiting approval"),
    ('pending', "Pending"),
    ('running', "Running"),
    ('done', "Done"),
    ('failed', "Failed (retried)"),
    ('dead', "Dead-letter"),
    ('cancelled', "Cancelled"),
]
JOB_KINDS = [
    ('process', "Process"),
    ('retry', "Automatic retry"),
    ('manual_retry', "Manual retry"),
    ('replay', "Replay"),
]
STALE_LOCK_MINUTES = 15


class IctRetryJob(models.Model):
    """Durable, database-backed job queue.

    Workers claim jobs with ``SELECT ... FOR UPDATE SKIP LOCKED`` so several
    cron workers never run the same job. A job left 'running' by a killed
    worker is put back after STALE_LOCK_MINUTES.
    """
    _name = 'ict.retry.job'
    _description = "Integration job"
    _order = 'scheduled_at desc, id desc'
    _rec_name = 'job_uuid'
    _check_company_auto = True

    job_uuid = fields.Char("Job ID", required=True, readonly=True, index=True, copy=False,
                           default=lambda self: str(uuid.uuid4()))
    transaction_id = fields.Many2one('ict.transaction', required=True, ondelete='cascade', index=True)
    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    kind = fields.Selection(JOB_KINDS, required=True, default='process')
    attempt_no = fields.Integer(required=True, default=1)
    priority = fields.Integer(default=10, help="Higher runs first.")
    scheduled_at = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    state = fields.Selection(JOB_STATES, required=True, default='pending', index=True)
    idempotency_key = fields.Char(required=True, readonly=True)
    requested_by_id = fields.Many2one('res.users', string="Requested by", readonly=True)
    request_reason = fields.Text(readonly=True)
    approved_by_id = fields.Many2one('res.users', readonly=True)
    locked_at = fields.Datetime(readonly=True)
    locked_by = fields.Char(readonly=True)
    finished_at = fields.Datetime(readonly=True)
    result_message = fields.Char(readonly=True)
    error_category = fields.Selection(related='transaction_id.error_category')

    _sql_constraints = [
        ('idempotency_unique', 'UNIQUE(idempotency_key)', "This job already exists."),
    ]

    def init(self):
        self.env.cr.execute("""
            CREATE INDEX IF NOT EXISTS ict_retry_job_claim_idx
                ON ict_retry_job (scheduled_at, priority) WHERE state = 'pending'
        """)

    @api.model
    def _create_for(self, tx, kind, reason, delay=0, approval=False, priority=10):
        attempt_no = tx.attempt_count + 1
        job = self.create({
            'transaction_id': tx.id,
            'integration_id': tx.integration_id.id,
            'kind': kind,
            'attempt_no': attempt_no,
            'priority': priority,
            'scheduled_at': fields.Datetime.now() + timedelta(seconds=delay),
            'state': 'awaiting_approval' if approval else 'pending',
            'idempotency_key': '%s:%s:%s:%s' % (tx.integration_id.id, tx.idempotency_key, attempt_no, uuid.uuid4().hex[:8]),
            'request_reason': reason,
        })
        if not approval and not delay:
            job._wake_worker()
        return job

    def _wake_worker(self):
        cron = self.env.ref('vax_ict_core.ir_cron_ict_process_jobs', raise_if_not_found=False)
        if cron and self:
            cron.sudo()._trigger(min(self.mapped('scheduled_at')))

    def _finish(self, state, message=''):
        self.sudo().write({'state': state, 'finished_at': fields.Datetime.now(), 'result_message': message,
                           'locked_at': False})

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------
    @api.model
    def _worker_id(self):
        return '%s:%s' % (socket.gethostname(), os.getpid())

    @api.model
    def _claim_next(self):
        """Lock and mark one due job as running. Returns an empty recordset when idle."""
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT j.id FROM ict_retry_job j
              JOIN ict_integration i ON i.id = j.integration_id
             WHERE j.state = 'pending' AND j.scheduled_at <= %s
               AND i.state = 'active' AND i.active
          ORDER BY j.priority DESC, j.scheduled_at, j.id
             LIMIT 1
               FOR UPDATE OF j SKIP LOCKED
        """, [fields.Datetime.now()])
        row = self.env.cr.fetchone()
        if not row:
            return self.browse()
        job = self.sudo().browse(row[0])
        job.write({'state': 'running', 'locked_at': fields.Datetime.now(), 'locked_by': self._worker_id()})
        return job

    @api.model
    def _recover_stale(self):
        limit = fields.Datetime.now() - timedelta(minutes=STALE_LOCK_MINUTES)
        stale = self.sudo().search([('state', '=', 'running'), ('locked_at', '<', limit)])
        for job in stale:
            _logger.warning("ICT job %s was left running by %s; putting it back", job.job_uuid, job.locked_by)
            job.transaction_id.attempt_ids.filtered(
                lambda a: a.job_id == job and a.outcome == 'running').write(
                {'outcome': 'abandoned', 'finished_at': fields.Datetime.now()})
            job.write({'state': 'pending', 'locked_at': False, 'locked_by': False,
                       'result_message': _("Recovered after the worker stopped")})
            if job.transaction_id.status == 'running':
                job.transaction_id.status = 'pending'
        return stale

    def _run(self):
        self.ensure_one()
        return self.transaction_id._execute(self)

    @api.model
    def _process_due_jobs(self, limit=100):
        """Process due jobs in the current transaction. Used by tests and the 'Run now' button."""
        done = 0
        while done < limit:
            job = self._claim_next()
            if not job:
                break
            job._run()
            done += 1
        return done

    @api.model
    def _cron_process_jobs(self):
        self._recover_stale()
        commit_progress(self.env)
        while True:
            job = self._claim_next()
            if not job:
                break
            commit_progress(self.env)  # make the claim visible to other workers
            try:
                job._run()
            except Exception:  # noqa: BLE001 - keep the worker alive; the job is retried later
                _logger.exception("ICT job %s crashed", job.job_uuid)
                self.env.cr.rollback()
                job.write({'state': 'pending', 'locked_at': False,
                           'scheduled_at': fields.Datetime.now() + timedelta(minutes=5),
                           'result_message': _("Worker error; retried in 5 minutes")})
            if commit_progress(self.env) <= 0:
                break

    # ------------------------------------------------------------------
    # UI actions
    # ------------------------------------------------------------------
    def action_approve(self):
        if not self.env.user.has_group('vax_ict_core.group_ict_manager'):
            raise UserError(_("Only Integration managers can approve replays."))
        for job in self:
            if job.state != 'awaiting_approval':
                raise UserError(_("Only jobs awaiting approval can be approved."))
            job.sudo().write({'state': 'pending', 'approved_by_id': self.env.uid,
                              'scheduled_at': fields.Datetime.now()})
            self.env['ict.audit.log'].log('replay_approve', job.transaction_id,
                                          _("Replay approved (job %s)", job.job_uuid))
        self._wake_worker()

    def action_cancel(self):
        for job in self:
            if job.state not in ('pending', 'awaiting_approval'):
                raise UserError(_("Only pending jobs can be cancelled."))
            job.sudo().write({'state': 'cancelled', 'finished_at': fields.Datetime.now()})
            tx = job.transaction_id.sudo()
            if tx.status in ('pending', 'failed'):
                tx.status = 'cancelled'
            self.env['ict.audit.log'].log('cancel', tx, _("Job %s cancelled", job.job_uuid))

    def action_run_now(self):
        """Move pending jobs to now and wake the worker."""
        pending = self.filtered(lambda j: j.state == 'pending')
        pending.sudo().write({'scheduled_at': fields.Datetime.now()})
        pending._wake_worker()
