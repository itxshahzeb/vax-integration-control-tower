import logging
from datetime import timedelta

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)


class IctSyncSchedule(models.Model):
    """Recurring work for one integration: backfill of missed records or a
    reconciliation of the last N days. Run by the 'ICT: run schedules' cron."""
    _name = 'ict.sync.schedule'
    _description = "Integration schedule"
    _inherit = ['ict.audited.mixin']
    _order = 'next_run_at, id'

    name = fields.Char(required=True)
    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    kind = fields.Selection([('backfill', "Backfill missed records"), ('reconciliation', "Reconciliation")],
                            required=True, default='backfill')
    interval = fields.Integer("Every (minutes)", required=True, default=60)
    window_days = fields.Integer("Window (days)", default=1)
    next_run_at = fields.Datetime(required=True, default=fields.Datetime.now)
    active = fields.Boolean(default=True)
    last_run_at = fields.Datetime(readonly=True)
    last_run_state = fields.Char(readonly=True)

    _sql_constraints = [
        ('interval_positive', 'CHECK(interval >= 5)',
         "Run at most every 5 minutes."),
    ]

    def _run(self):
        self.ensure_one()
        integration = self.integration_id
        now = fields.Datetime.now()
        if self.kind == 'backfill':
            queued = integration._run_backfill(now - timedelta(days=self.window_days or 1))
            state = _("Failed: %s", integration.last_sync_state) if queued is False else _("%s queued", queued)
        else:
            run = self.env['ict.reconciliation']._run_scheduled(integration, days=self.window_days or 1)
            state = dict(run._fields['state'].selection).get(run.state)
        self.with_context(ict_no_audit=True).write({
            'last_run_at': now, 'last_run_state': state,
            'next_run_at': now + timedelta(minutes=self.interval)})

    @api.model
    def _cron_run_schedules(self):
        due = self.sudo().search([('active', '=', True), ('next_run_at', '<=', fields.Datetime.now()),
                                  ('integration_id.state', '=', 'active')])
        Cron = self.env['ir.cron']
        Cron._commit_progress(remaining=len(due))
        for schedule in due:
            try:
                schedule._run()
            except Exception:  # noqa: BLE001
                _logger.exception("ICT schedule %s failed", schedule.id)
                self.env.cr.rollback()
                schedule.with_context(ict_no_audit=True).write({
                    'last_run_at': fields.Datetime.now(), 'last_run_state': _("Error, see the server log"),
                    'next_run_at': fields.Datetime.now() + timedelta(minutes=schedule.interval)})
            if Cron._commit_progress(1) <= 0:
                break
