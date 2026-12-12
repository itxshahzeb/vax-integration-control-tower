import logging
import time

from psycopg2 import IntegrityError

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import mute_logger

from ..services import backoff
from ..services.errors import (ALERT_ADMIN, ERROR_CATEGORIES, UNKNOWN, UNKNOWN_MAX_ATTEMPTS, IctError,
                               classify_exception)
from ..services.sanitize import safe_message

_logger = logging.getLogger(__name__)

TX_STATUS = [
    ('pending', "Pending"),
    ('running', "Running"),
    ('success', "Success"),
    ('failed', "Failed, will retry"),
    ('dead', "Dead-letter"),
    ('cancelled', "Cancelled"),
]


class IctTransaction(models.Model):
    """One logical synchronisation: may take several processing attempts."""
    _name = 'ict.transaction'
    _description = "Integration transaction"
    _inherit = ['mail.thread']
    _order = 'create_date desc, id desc'
    _check_company_auto = True

    name = fields.Char(compute='_compute_name', store=True)
    integration_id = fields.Many2one('ict.integration', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    connector_key = fields.Char(related='integration_id.connector_key', store=True, string="Connector")
    external_id = fields.Char("External ID", index=True)
    external_reference = fields.Char(index=True)
    direction = fields.Selection([('inbound', "Inbound"), ('outbound', "Outbound")], default='inbound',
                                 required=True)
    event_type = fields.Char(index=True)
    odoo_model = fields.Char("Odoo model")
    odoo_res_id = fields.Many2oneReference("Odoo record ID", model_field='odoo_model')
    odoo_record_name = fields.Char("Odoo record", readonly=True)
    status = fields.Selection(TX_STATUS, default='pending', required=True, index=True, tracking=True)
    attempt_count = fields.Integer(readonly=True)
    first_attempt_at = fields.Datetime(readonly=True)
    last_attempt_at = fields.Datetime(readonly=True)
    finished_at = fields.Datetime(readonly=True)
    duration_ms = fields.Integer("Duration (ms)", readonly=True, group_operator='avg')
    error_code = fields.Char(readonly=True)
    error_category = fields.Selection(ERROR_CATEGORIES, readonly=True, index=True)
    safe_error_message = fields.Text("Error", readonly=True)
    result_message = fields.Char(readonly=True)
    idempotency_key = fields.Char(required=True, readonly=True)
    job_reference = fields.Char("Last job", readonly=True)
    event_ids = fields.One2many('ict.event', 'transaction_id', string="Events")
    attempt_ids = fields.One2many('ict.transaction.attempt', 'transaction_id', string="Attempts")
    job_ids = fields.One2many('ict.retry.job', 'transaction_id', string="Jobs")
    incident_ids = fields.Many2many('ict.incident', string="Incidents")
    reconciliation_line_ids = fields.One2many('ict.reconciliation.line', 'transaction_id', string="Reconciliation")
    is_retry_eligible = fields.Boolean(compute='_compute_is_retry_eligible')
    event_count = fields.Integer(compute='_compute_counts')
    incident_count = fields.Integer(compute='_compute_counts')
    reconciliation_count = fields.Integer(compute='_compute_counts')
    audit_count = fields.Integer(compute='_compute_counts')

    _sql_constraints = [
        ('idempotency_unique', 'UNIQUE(integration_id, idempotency_key)',
         "This operation is already registered for the integration."),
    ]

    def init(self):
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS ict_transaction_status_create_idx ON ict_transaction (status, create_date)")

    @api.depends('external_reference', 'external_id', 'event_type')
    def _compute_name(self):
        for tx in self:
            tx.name = '%s · %s' % (tx.event_type or _("transaction"), tx.external_reference or tx.external_id or '?')

    @api.depends('status', 'job_ids.state')
    def _compute_is_retry_eligible(self):
        for tx in self:
            tx.is_retry_eligible = tx.status in ('failed', 'dead', 'cancelled') and not any(
                j.state in ('pending', 'running', 'awaiting_approval') for j in tx.job_ids)

    def _compute_counts(self):
        for tx in self:
            tx.event_count = len(tx.event_ids)
            tx.incident_count = len(tx.incident_ids)
            tx.reconciliation_count = len(tx.reconciliation_line_ids)
            tx.audit_count = self.env['ict.audit.log'].search_count(
                [('model_name', '=', self._name), ('record_id', '=', tx.id)])

    # ------------------------------------------------------------------
    # Creation and queueing
    # ------------------------------------------------------------------
    @api.model
    def _get_or_create(self, integration, idempotency_key, vals):
        self = self.sudo()
        existing = self.search([('integration_id', '=', integration.id),
                                ('idempotency_key', '=', idempotency_key)], limit=1)
        if existing:
            return existing
        try:
            with mute_logger('odoo.sql_db'), self.env.cr.savepoint():
                return self.with_context(mail_create_nolog=True).create(
                    dict(vals, integration_id=integration.id, idempotency_key=idempotency_key))
        except IntegrityError:
            return self.search([('integration_id', '=', integration.id),
                                ('idempotency_key', '=', idempotency_key)], limit=1)

    def _enqueue(self, kind='process', reason='', delay=0, approval=False, priority=10):
        """Create the next job of this transaction unless one is already waiting."""
        self.ensure_one()
        waiting = self.job_ids.filtered(lambda j: j.state in ('pending', 'running', 'awaiting_approval'))
        if waiting:
            return waiting[:1]
        job = self.env['ict.retry.job'].sudo()._create_for(self, kind, reason, delay=delay, approval=approval,
                                                           priority=priority)
        self.sudo().job_reference = job.job_uuid
        if self.status in ('dead', 'cancelled') or (self.status == 'success' and kind == 'replay'):
            self.sudo().status = 'pending'
        return job

    # ------------------------------------------------------------------
    # Execution (called by the worker for one claimed job)
    # ------------------------------------------------------------------
    def _execute(self, job):
        """Run one attempt. Every outcome is recorded; nothing is raised."""
        self.ensure_one()
        tx = self.sudo()
        integration = tx.integration_id
        if tx.status == 'success' and job.kind != 'replay':
            job._finish('done', _("Already processed; nothing to do."))
            return 'noop'

        attempt_no = tx.attempt_count + 1
        now = fields.Datetime.now()
        attempt = self.env['ict.transaction.attempt'].sudo().create({
            'transaction_id': tx.id, 'attempt_no': attempt_no, 'started_at': now, 'job_id': job.id,
            'kind': job.kind,
        })
        tx.write({'status': 'running', 'attempt_count': attempt_no, 'last_attempt_at': now,
                  'first_attempt_at': tx.first_attempt_at or now})
        started = time.monotonic()
        service = None
        try:
            with self.env.cr.savepoint():
                service = integration._get_service()
                event = tx.event_ids[:1]
                payload = event._payload_for_processing() if event else None
                if payload is None:
                    payload = service.fetch_payload(tx)
                result = service.process(tx, payload, replay=job.kind == 'replay') or {}
        except Exception as exc:  # noqa: BLE001 - classified and stored below
            err = classify_exception(exc)
            if not isinstance(exc, IctError):
                _logger.exception("ICT transaction %s failed", tx.id)
            duration = int((time.monotonic() - started) * 1000)
            attempt.write({
                'finished_at': fields.Datetime.now(), 'duration_ms': duration, 'outcome': 'failed',
                'http_status': err.http_status or (service and service.last_http_status) or 0,
                'error_category': err.category, 'safe_error_message': safe_message(err.message),
            })
            return tx._handle_failure(job, err, attempt_no, duration)

        duration = int((time.monotonic() - started) * 1000)
        record = None
        if result.get('odoo_model') and result.get('odoo_res_id'):
            record = self.env[result['odoo_model']].sudo().browse(result['odoo_res_id']).exists()
        attempt.write({'finished_at': fields.Datetime.now(), 'duration_ms': duration, 'outcome': 'success',
                       'http_status': service.last_http_status or 0})
        tx.write({
            'status': 'success', 'finished_at': fields.Datetime.now(), 'duration_ms': duration,
            'error_category': False, 'error_code': False, 'safe_error_message': False,
            'result_message': safe_message(result.get('message') or '', 250),
            'odoo_model': record and record._name or tx.odoo_model,
            'odoo_res_id': record and record.id or tx.odoo_res_id,
            'odoo_record_name': record and record.display_name or tx.odoo_record_name,
        })
        tx.event_ids._mark_processed('processed')
        job._finish('done', tx.result_message or _("Processed"))
        integration._note_success()
        return 'success'

    def _handle_failure(self, job, err, attempt_no, duration):
        tx = self.sudo()
        integration = tx.integration_id
        retryable = err.category in integration._retryable_categories() and attempt_no < integration.retry_limit
        if err.category == UNKNOWN and attempt_no >= UNKNOWN_MAX_ATTEMPTS:
            retryable = False
        vals = {
            'error_category': err.category, 'error_code': err.code or (err.http_status and str(err.http_status)),
            'safe_error_message': safe_message(err.message), 'duration_ms': duration,
        }
        if retryable:
            delay = backoff.next_delay(attempt_no, integration.backoff_base, integration.backoff_max,
                                       retry_after=err.retry_after)
            tx.write(dict(vals, status='failed'))
            job._finish('failed', safe_message(err.message, 250))
            tx._enqueue(kind='retry' if job.kind != 'replay' else 'replay',
                        reason=_("Automatic retry %(n)s after %(cat)s", n=attempt_no + 1, cat=err.category),
                        delay=delay)
            tx.event_ids._mark_processed('failed')
            return 'retry'

        tx.write(dict(vals, status='dead', finished_at=fields.Datetime.now()))
        job._finish('dead', safe_message(err.message, 250))
        tx.event_ids._mark_processed('dead')
        Rule = self.env['ict.alert.rule']
        if err.category in ALERT_ADMIN:
            Rule._trigger('auth_failure', integration, transaction=tx,
                          title=_("%(name)s: %(cat)s failure", name=integration.name, cat=err.category),
                          details=err.message, default_severity='high')
        elif integration.dead_letter_incident:
            Rule._trigger('dead_letter', integration, transaction=tx,
                          title=_("%(name)s: %(type)s dead-lettered", name=integration.name,
                                  type=tx.event_type or _("transaction")),
                          details=err.message, default_severity=integration.dead_letter_severity,
                          dedup_suffix=err.category)
        return 'dead'

    # ------------------------------------------------------------------
    # UI actions
    # ------------------------------------------------------------------
    def action_retry(self):
        return self._open_recovery_wizard('retry')

    def action_replay(self):
        return self._open_recovery_wizard('replay')

    def _open_recovery_wizard(self, mode):
        return {
            'type': 'ir.actions.act_window',
            'name': _("Retry") if mode == 'retry' else _("Replay"),
            'res_model': 'ict.recovery.wizard',
            'view_mode': 'form',
            'views': [[False, 'form']],
            'target': 'new',
            'context': {'default_transaction_ids': self.ids, 'default_mode': mode},
        }

    def _request_recovery(self, mode, reason):
        """Queue a manual retry or replay. Checks permission and eligibility."""
        user = self.env.user
        if not user.has_group('vax_ict_core.group_ict_operator'):
            raise UserError(_("Only Integration operators can retry or replay transactions."))
        if not (reason or '').strip():
            raise UserError(_("Give a reason."))
        is_manager = user.has_group('vax_ict_core.group_ict_manager')
        jobs = self.env['ict.retry.job']
        for tx in self:
            if mode == 'retry' and not tx.is_retry_eligible:
                raise UserError(_("%s cannot be retried: only failed, dead-lettered or cancelled transactions "
                                  "without a waiting job can.", tx.name))
            if mode == 'replay' and any(j.state in ('pending', 'running', 'awaiting_approval') for j in tx.job_ids):
                raise UserError(_("%s already has a waiting job.", tx.name))
            approval = mode == 'replay' and not is_manager
            job = tx._enqueue(kind='manual_retry' if mode == 'retry' else 'replay', reason=reason,
                              approval=approval, priority=20)
            job.sudo().write({'requested_by_id': user.id})
            self.env['ict.audit.log'].log(mode, tx, _("%(mode)s requested%(approval)s: %(reason)s",
                                                      mode=mode.capitalize(),
                                                      approval=_(" (awaiting approval)") if approval else '',
                                                      reason=reason))
            jobs |= job
        jobs.filtered(lambda j: j.state == 'pending')._wake_worker()
        return jobs

    def action_create_incident(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'ict.incident', 'view_mode': 'form', 'target': 'current',
            'context': {
                'default_integration_id': self.integration_id.id,
                'default_title': _("Investigate %s", self.name),
                'default_transaction_ids': [(6, 0, self.ids)],
                'default_root_cause': self.safe_error_message,
            },
        }

    def action_open_odoo_record(self):
        self.ensure_one()
        if not self.odoo_model or not self.odoo_res_id:
            raise UserError(_("No Odoo record is linked yet."))
        return {'type': 'ir.actions.act_window', 'res_model': self.odoo_model, 'res_id': self.odoo_res_id,
                'view_mode': 'form', 'target': 'current'}

    def action_view_events(self):
        return {'type': 'ir.actions.act_window', 'name': _("Events"), 'res_model': 'ict.event',
                'view_mode': 'tree,form', 'domain': [('transaction_id', 'in', self.ids)]}

    def action_view_incidents(self):
        return {'type': 'ir.actions.act_window', 'name': _("Incidents"), 'res_model': 'ict.incident',
                'view_mode': 'tree,form', 'domain': [('id', 'in', self.incident_ids.ids)]}

    def action_view_reconciliation(self):
        return {'type': 'ir.actions.act_window', 'name': _("Reconciliation lines"),
                'res_model': 'ict.reconciliation.line', 'view_mode': 'tree,form',
                'domain': [('transaction_id', 'in', self.ids)]}

    def action_view_audit(self):
        return {'type': 'ir.actions.act_window', 'name': _("Audit"), 'res_model': 'ict.audit.log',
                'view_mode': 'tree', 'domain': [('model_name', '=', self._name), ('record_id', 'in', self.ids)]}


class IctTransactionAttempt(models.Model):
    _name = 'ict.transaction.attempt'
    _description = "Transaction processing attempt"
    _order = 'transaction_id, attempt_no desc, id desc'

    transaction_id = fields.Many2one('ict.transaction', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='transaction_id.company_id', store=True, index=True)
    integration_id = fields.Many2one(related='transaction_id.integration_id', store=True)
    job_id = fields.Many2one('ict.retry.job', ondelete='set null')
    kind = fields.Selection([('process', "Process"), ('retry', "Automatic retry"), ('manual_retry', "Manual retry"),
                             ('replay', "Replay")])
    attempt_no = fields.Integer(required=True)
    started_at = fields.Datetime(required=True)
    finished_at = fields.Datetime()
    outcome = fields.Selection([('running', "Running"), ('success', "Success"), ('failed', "Failed"),
                                ('abandoned', "Abandoned (worker stopped)")], default='running', required=True)
    http_status = fields.Integer("HTTP status")
    duration_ms = fields.Integer("Duration (ms)", group_operator='avg')
    error_category = fields.Selection(ERROR_CATEGORIES)
    safe_error_message = fields.Text("Error")
