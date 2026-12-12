import logging
import secrets
from datetime import timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services import crypto
from ..services.cron import commit_progress
from ..services.errors import IctError, classify_exception
from ..services.registry import get_service_class

_logger = logging.getLogger(__name__)

ENVIRONMENTS = [('test', "Test"), ('live', "Live")]
STATES = [('draft', "Draft"), ('active', "Active"), ('paused', "Paused"), ('error', "Error")]
HEALTH = [('unknown', "Unknown"), ('healthy', "Healthy"), ('degraded', "Degraded"), ('down', "Down")]


def _tz_list(self):
    return [(tz, tz) for tz in sorted(pytz.all_timezones, key=lambda tz: tz if not tz.startswith('Etc/') else '_')]


class IctTag(models.Model):
    _name = 'ict.tag'
    _description = "Integration tag"

    name = fields.Char(required=True, translate=True)
    color = fields.Integer()

    _sql_constraints = [
        ('name_unique', 'UNIQUE(name)', "Tag names must be unique."),
    ]


class IctIntegration(models.Model):
    _name = 'ict.integration'
    _description = "Integration"
    _inherit = ['mail.thread', 'mail.activity.mixin', 'ict.audited.mixin']
    _order = 'sequence, name'
    _check_company_auto = True

    # General
    name = fields.Char(required=True, tracking=True)
    sequence = fields.Integer(default=10)
    connector_id = fields.Many2one('ict.connector', required=True, ondelete='restrict', tracking=True)
    connector_key = fields.Char(related='connector_id.technical_key', store=True, index=True)
    company_id = fields.Many2one('res.company', required=True, index=True, default=lambda self: self.env.company,
                                 tracking=True)
    environment = fields.Selection(ENVIRONMENTS, required=True, default='test', tracking=True)
    state = fields.Selection(STATES, required=True, default='draft', tracking=True, index=True, copy=False)
    active = fields.Boolean(default=True)
    timezone = fields.Selection(_tz_list, default=lambda self: self.env.user.tz or 'UTC')
    owner_id = fields.Many2one('res.users', string="Owner", default=lambda self: self.env.user, tracking=True,
                               domain="[('share', '=', False)]")
    tag_ids = fields.Many2many('ict.tag', string="Tags")
    color = fields.Integer()

    # Authentication
    credential_ids = fields.One2many('ict.credential', 'integration_id', string="Credentials")
    credentials_complete = fields.Boolean(compute='_compute_credentials_complete')
    last_connection_test_at = fields.Datetime(readonly=True, copy=False)
    last_connection_test_ok = fields.Boolean(readonly=True, copy=False)
    last_connection_message = fields.Char(readonly=True, copy=False)
    token_expires_at = fields.Datetime("Token expiry", copy=False,
                                       help="When the provider token expires, if it does. Leave empty otherwise.")

    # Webhooks
    webhook_token = fields.Char(copy=False, readonly=True, index=True, groups='vax_ict_core.group_ict_manager',
                                default=lambda self: secrets.token_urlsafe(24))
    webhook_url = fields.Char(compute='_compute_webhook_url', groups='vax_ict_core.group_ict_manager')
    webhook_setup_info = fields.Text(compute='_compute_webhook_setup_info')
    webhook_verified = fields.Boolean("Signature verified", readonly=True, copy=False,
                                      help="Set when a webhook with a valid signature arrives.")
    last_webhook_at = fields.Datetime(readonly=True, copy=False)
    webhook_max_bytes = fields.Integer("Max webhook size (bytes)", default=1024 * 1024)
    webhook_rejected_count = fields.Integer("Rejected deliveries", readonly=True, copy=False, default=0)
    last_rejected_at = fields.Datetime(readonly=True, copy=False)

    # Synchronization
    direction = fields.Selection([('inbound', "Inbound"), ('outbound', "Outbound"), ('both', "Both")],
                                 default='inbound', required=True)
    sync_interval = fields.Integer("Sync interval (minutes)", default=60,
                                   help="Scheduled backfill of missed records; 0 disables it.")
    sync_window_days = fields.Integer("Backfill window (days)", default=3)
    batch_size = fields.Integer(default=50)
    pagination_state = fields.Char(readonly=True, copy=False)
    last_sync_at = fields.Datetime("Last attempt", readonly=True, copy=False)
    last_success_at = fields.Datetime("Last success", readonly=True, copy=False)
    last_sync_state = fields.Char(readonly=True, copy=False)

    # Recovery
    retry_limit = fields.Integer("Max attempts", default=5)
    backoff_base = fields.Integer("Backoff base (s)", default=30)
    backoff_max = fields.Integer("Backoff cap (s)", default=3600)
    retry_rate_limit = fields.Boolean("Retry rate limits", default=True)
    retry_network = fields.Boolean("Retry network errors", default=True)
    retry_provider_server = fields.Boolean("Retry provider 5xx", default=True)
    retry_unknown = fields.Boolean("Retry unknown errors", default=True,
                                   help="Unknown errors are retried at most twice.")
    dead_letter_incident = fields.Boolean("Incident on dead-letter", default=True)
    dead_letter_severity = fields.Selection([('low', "Low"), ('medium', "Medium"), ('high', "High"),
                                             ('critical', "Critical")], default='medium')

    # Monitoring
    health = fields.Selection(HEALTH, default='unknown', readonly=True, copy=False, tracking=True)
    health_message = fields.Char(readonly=True, copy=False)
    last_health_check_at = fields.Datetime(readonly=True, copy=False)
    active_health_check = fields.Boolean(
        "Call the provider for health", default=True,
        help="Once an hour, run the connection test as part of the health check.")
    failure_rate_threshold = fields.Float("Degraded above (%)", default=20.0)
    stale_after_hours = fields.Integer("Stale after (hours)", default=24,
                                       help="Degraded when no successful transaction for this long. 0 disables.")
    error_rate_24h = fields.Float("Failure rate 24h (%)", readonly=True, copy=False)
    avg_duration_ms = fields.Integer("Avg processing (ms)", readonly=True, copy=False)

    # Retention
    store_raw_payload = fields.Boolean(
        "Keep raw payloads", help="Off by default: raw payloads are wiped once processed. "
                                  "When on, administrators can read them until the retention below.")
    payload_retention_days = fields.Integer("Raw payloads (days)", default=7)
    event_retention_days = fields.Integer("Events (days)", default=90)
    transaction_retention_days = fields.Integer("Transactions (days)", default=180)
    reconciliation_retention_days = fields.Integer("Reconciliation results (days)", default=365)
    redact_keys = fields.Char("Extra keys to redact", help="Comma-separated payload keys, on top of the defaults.")

    # Relations and counters
    mapping_ids = fields.One2many('ict.mapping', 'integration_id', string="Mappings")
    schedule_ids = fields.One2many('ict.sync.schedule', 'integration_id', string="Schedules")
    alert_rule_ids = fields.One2many('ict.alert.rule', 'integration_id', string="Alert rules")
    event_count = fields.Integer(compute='_compute_counts')
    transaction_count = fields.Integer(compute='_compute_counts')
    failed_count = fields.Integer(compute='_compute_counts')
    open_incident_count = fields.Integer(compute='_compute_counts')
    pending_job_count = fields.Integer(compute='_compute_counts')

    @api.constrains('retry_limit', 'backoff_base', 'backoff_max', 'batch_size', 'webhook_max_bytes')
    def _check_limits(self):
        for rec in self:
            if not 1 <= rec.retry_limit <= 25:
                raise ValidationError(_("Max attempts must be between 1 and 25."))
            if rec.backoff_base < 1 or rec.backoff_max < rec.backoff_base:
                raise ValidationError(_("The backoff cap must be at least the backoff base."))
            if not 1 <= rec.batch_size <= 250:
                raise ValidationError(_("Batch size must be between 1 and 250."))
            if not 1024 <= rec.webhook_max_bytes <= 10 * 1024 * 1024:
                raise ValidationError(_("The webhook size limit must be between 1 KB and 10 MB."))

    # ------------------------------------------------------------------
    # Computes
    # ------------------------------------------------------------------
    @api.depends('credential_ids.is_set')
    def _compute_credentials_complete(self):
        for rec in self:
            rec.credentials_complete = bool(rec.credential_ids) and all(rec.credential_ids.mapped('is_set'))

    @api.depends('webhook_token')
    def _compute_webhook_url(self):
        base = self.env['ir.config_parameter'].sudo().get_param('web.base.url', '')
        for rec in self:
            rec.webhook_url = rec.webhook_token and '%s/ict/webhook/%s' % (base, rec.webhook_token)

    @api.depends('connector_key')
    def _compute_webhook_setup_info(self):
        for rec in self:
            cls = get_service_class(rec.connector_key) if rec.connector_key else None
            rec.webhook_setup_info = cls(rec).webhook_setup_info() if cls and rec.id else ''

    def _compute_counts(self):
        Event, Tx = self.env['ict.event'], self.env['ict.transaction']
        domain = [('integration_id', 'in', self.ids)]
        def count(Model, dom):
            groups = Model._read_group(dom, ['integration_id'], ['integration_id'], lazy=False)
            return {g['integration_id'][0]: g['__count'] for g in groups}

        events = count(Event, domain)
        txs = count(Tx, domain)
        failed = count(Tx, domain + [('status', 'in', ('failed', 'dead'))])
        incidents = count(self.env['ict.incident'],
                          domain + [('state', 'not in', ('resolved', 'closed', 'ignored'))])
        jobs = count(self.env['ict.retry.job'],
                     domain + [('state', 'in', ('pending', 'running', 'awaiting_approval'))])
        for rec in self:
            rec.event_count = events.get(rec.id, 0)
            rec.transaction_count = txs.get(rec.id, 0)
            rec.failed_count = failed.get(rec.id, 0)
            rec.open_incident_count = incidents.get(rec.id, 0)
            rec.pending_job_count = jobs.get(rec.id, 0)

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._ensure_credentials()
        return records

    def write(self, vals):
        res = super().write(vals)
        if 'connector_id' in vals:
            self._ensure_credentials()
        return res

    def copy_data(self, default=None):
        vals_list = super().copy_data(default)
        return [dict(vals, name=_("%s (copy)", rec.name)) for rec, vals in zip(self, vals_list)]

    def _ensure_credentials(self):
        for rec in self:
            cls = get_service_class(rec.connector_key)
            if not cls:
                continue
            existing = set(rec.credential_ids.mapped('key'))
            self.env['ict.credential'].sudo().create([
                {'integration_id': rec.id, 'key': key, 'label': label}
                for key, label, _help in cls.credential_keys if key not in existing
            ])

    # ------------------------------------------------------------------
    # Service access
    # ------------------------------------------------------------------
    def _get_service(self):
        self.ensure_one()
        cls = get_service_class(self.connector_key)
        if not cls or not self.connector_id.active:
            raise IctError(_("The %s connector is not installed.", self.connector_id.name or self.connector_key))
        return cls(self)

    def _get_credential(self, key):
        self.ensure_one()
        cred = self.sudo().credential_ids.filtered(lambda c: c.key == key)
        return cred._reveal() if cred and cred.is_set else ''

    def _can_manage_credentials(self):
        self.ensure_one()
        user = self.env.user
        if user.has_group('vax_ict_core.group_ict_admin'):
            return True
        # Managers may only rotate credentials of test integrations.
        return user.has_group('vax_ict_core.group_ict_manager') and self.environment == 'test'

    def _set_credential(self, key, value):
        self.ensure_one()
        if not self._can_manage_credentials():
            raise AccessError(_("Only Integration administrators can change live credentials."))
        if not crypto.is_configured():
            raise UserError(_("No encryption key is configured. Add 'ict_encryption_key' to the Odoo "
                              "configuration file and restart the server."))
        value = (value or '').strip()
        if not value:
            raise UserError(_("The value is empty."))
        cred = self.sudo().credential_ids.filtered(lambda c: c.key == key)
        if not cred:
            cred = self.env['ict.credential'].sudo().create({'integration_id': self.id, 'key': key, 'label': key})
        replaced = cred.is_set
        cred._store(value)
        self.env['ict.audit.log'].log(
            'credential', self,
            _("%(action)s credential '%(key)s' (fingerprint %(fp)s)",
              action=_("Replaced") if replaced else _("Set"), key=key, fp=cred.fingerprint))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def action_test_connection(self):
        self.ensure_one()
        self.check_access_rights('write')
        self.check_access_rule('write')
        try:
            message = self._get_service().test_connection()
            ok = True
        except Exception as exc:  # noqa: BLE001 - every failure is reported, never raised to the UI raw
            err = classify_exception(exc)
            if not isinstance(exc, IctError):
                _logger.exception("ICT connection test failed for integration %s", self.id)
            message, ok = err.message, False
        self.with_context(ict_no_audit=True).sudo().write({
            'last_connection_test_at': fields.Datetime.now(),
            'last_connection_test_ok': ok,
            'last_connection_message': message[:250],
        })
        self.env['ict.audit.log'].log('connection_test', self, _("Connection test: %s", ok and _("OK") or message))
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'title': _("Connection OK") if ok else _("Connection failed"),
                'message': message, 'type': 'success' if ok else 'danger', 'sticky': not ok,
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

    def action_activate(self):
        for rec in self:
            if not rec.credentials_complete:
                raise UserError(_("Set every credential of %s before activating it.", rec.name))
            rec.state = 'active'
            rec._ensure_default_schedules()
            self.env['ict.audit.log'].log('state', rec, _("Activated"))

    def _ensure_default_schedules(self):
        Schedule = self.env['ict.sync.schedule'].sudo()
        for rec in self:
            kinds = set(Schedule.with_context(active_test=False).search(
                [('integration_id', '=', rec.id)]).mapped('kind'))
            vals = []
            if 'backfill' not in kinds and rec.sync_interval:
                vals.append({'name': _("Backfill missed records"), 'kind': 'backfill',
                             'interval': max(rec.sync_interval, 5), 'window_days': rec.sync_window_days or 1})
            if 'reconciliation' not in kinds:
                vals.append({'name': _("Daily reconciliation"), 'kind': 'reconciliation', 'interval': 1440,
                             'window_days': 2,
                             'next_run_at': fields.Datetime.now() + timedelta(hours=1)})
            Schedule.create([dict(v, integration_id=rec.id) for v in vals])

    def action_pause(self):
        self.write({'state': 'paused'})

    def action_reset_draft(self):
        self.write({'state': 'draft'})

    def action_regenerate_webhook_token(self):
        if not self.env.user.has_group('vax_ict_core.group_ict_admin'):
            raise AccessError(_("Only Integration administrators can change the webhook URL."))
        for rec in self:
            rec.sudo().webhook_token = secrets.token_urlsafe(24)
            rec.webhook_verified = False

    def action_set_credentials(self):
        self.ensure_one()
        if not self._can_manage_credentials():
            raise AccessError(_("Only Integration administrators can change live credentials."))
        return {
            'type': 'ir.actions.act_window',
            'name': _("Set credentials"),
            'res_model': 'ict.credential.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_integration_id': self.id},
        }

    def action_backfill(self):
        """Fetch records changed in the backfill window and queue the ones not seen yet."""
        self.ensure_one()
        if self.state != 'active':
            raise UserError(_("Activate the integration first."))
        date_from = fields.Datetime.now() - timedelta(days=self.sync_window_days or 1)
        queued = self._run_backfill(date_from)
        if queued is False:
            return {
                'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': _("Backfill failed"), 'type': 'danger', 'sticky': True,
                           'message': self.last_sync_state},
            }
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'title': _("Backfill"), 'type': 'info',
                       'message': _("%s new record(s) queued.", queued)},
        }

    def _run_backfill(self, date_from, date_to=None):
        self.ensure_one()
        now = fields.Datetime.now()
        try:
            envelopes = self._get_service().backfill(date_from, date_to)
        except Exception as exc:  # noqa: BLE001
            err = classify_exception(exc)
            if not isinstance(exc, IctError):
                _logger.exception("ICT backfill failed for integration %s", self.id)
            self.sudo().with_context(ict_no_audit=True).write({'last_sync_at': now, 'last_sync_state': err.message[:250]})
            self.env['ict.incident']._from_error(self, err, title=_("Backfill failed: %s", self.name))
            return False
        Event = self.env['ict.event'].sudo()
        queued = 0
        for envelope in envelopes:
            event, created = Event._ingest(self, envelope, raw_body=None, signature_valid=False, source='backfill')
            queued += int(created)
        self.sudo().with_context(ict_no_audit=True).write({
            'last_sync_at': now, 'last_sync_state': _("%(n)s fetched, %(q)s new", n=len(envelopes), q=queued)})
        return queued

    def action_view_transactions(self):
        return self._open_related('ict.transaction', _("Transactions"))

    def action_view_failed(self):
        return self._open_related('ict.transaction', _("Failed transactions"), [('status', 'in', ('failed', 'dead'))])

    def action_view_events(self):
        return self._open_related('ict.event', _("Events"))

    def action_view_incidents(self):
        return self._open_related('ict.incident', _("Incidents"), [('state', 'not in', ('resolved', 'closed', 'ignored'))])

    def action_view_jobs(self):
        return self._open_related('ict.retry.job', _("Retry queue"))

    def _open_related(self, model, name, extra=None):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': name, 'res_model': model,
            'view_mode': 'tree,form', 'domain': [('integration_id', '=', self.id)] + (extra or []),
            'context': {'default_integration_id': self.id},
        }

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------
    def _retryable_categories(self):
        self.ensure_one()
        cats = set()
        if self.retry_rate_limit:
            cats.add('rate_limit')
        if self.retry_network:
            cats.add('network')
        if self.retry_provider_server:
            cats.add('provider_server')
        if self.retry_unknown:
            cats.add('unknown')
        return cats

    def _note_success(self):
        self.sudo().with_context(ict_no_audit=True).write({'last_success_at': fields.Datetime.now()})

    @api.model
    def _cron_health_check(self):
        for rec in self.sudo().search([('state', 'in', ('active', 'error'))]):
            try:
                rec._update_health()
            except Exception:  # noqa: BLE001 - one broken integration must not stop the others
                _logger.exception("ICT health check failed for integration %s", rec.id)
            commit_progress(self.env)

    def _update_health(self):
        self.ensure_one()
        now = fields.Datetime.now()
        since = now - timedelta(hours=24)
        Tx = self.env['ict.transaction'].sudo()
        domain = [('integration_id', '=', self.id), ('create_date', '>=', since)]
        total = Tx.search_count(domain)
        failed = Tx.search_count(domain + [('status', 'in', ('failed', 'dead'))])
        [res] = Tx._read_group(domain + [('status', '=', 'success')], ['duration_ms:avg'], [])
        avg = res['duration_ms']
        rate = round(100.0 * failed / total, 1) if total else 0.0

        api_ok, api_message = True, ''
        if self.active_health_check and (not self.last_health_check_at
                                         or self.last_health_check_at < now - timedelta(minutes=55)):
            try:
                api_message = self._get_service().health_check()
            except Exception as exc:  # noqa: BLE001
                err = classify_exception(exc)
                api_ok, api_message = False, err.message
            self.with_context(ict_no_audit=True).write({
                'last_health_check_at': now,
                'last_connection_test_ok': api_ok,
                'last_connection_test_at': now,
                'last_connection_message': (api_message or '')[:250],
            })
        elif self.last_connection_test_at and not self.last_connection_test_ok:
            api_ok, api_message = False, self.last_connection_message

        stale = bool(self.stale_after_hours and self.last_success_at
                     and self.last_success_at < now - timedelta(hours=self.stale_after_hours))
        if not api_ok:
            health, message = 'down', api_message
        elif total and rate >= self.failure_rate_threshold:
            health, message = 'degraded', _("%(rate)s%% of %(total)s transactions failed in 24h", rate=rate, total=total)
        elif stale:
            health, message = 'degraded', _("No successful transaction for %s hours", self.stale_after_hours)
        else:
            health, message = 'healthy', _("%s transactions in 24h", total) if total else _("No traffic in 24h")
        previous = self.health
        self.with_context(ict_no_audit=True).write({
            'health': health, 'health_message': message, 'error_rate_24h': rate, 'avg_duration_ms': int(avg or 0),
        })
        if health != previous and health in ('down', 'degraded'):
            self.env['ict.alert.rule']._trigger(
                'health_down' if health == 'down' else 'failure_rate', self,
                title=_("%(name)s is %(health)s", name=self.name, health=dict(HEALTH)[health]),
                details=message, value=rate)

    # ------------------------------------------------------------------
    # Retention
    # ------------------------------------------------------------------
    @api.model
    def _cron_retention(self):
        """Purge raw payloads, old events, transactions and reconciliation results
        per integration, and old audit rows per the global setting. Audited."""
        now = fields.Datetime.now()
        for rec in self.sudo().with_context(active_test=False).search([]):
            counts = rec._purge(now)
            if any(counts.values()):
                self.env['ict.audit.log'].log('purge', rec, _(
                    "Purged %(raw)s raw payloads, %(ev)s events, %(tx)s transactions, %(rec)s reconciliation runs",
                    raw=counts['raw'], ev=counts['events'], tx=counts['transactions'], rec=counts['runs']))
            commit_progress(self.env)
        days = int(self.env['ir.config_parameter'].sudo().get_param('vax_ict_core.audit_retention_days', 730))
        if days > 0:
            old = self.env['ict.audit.log'].sudo().search([('timestamp', '<', now - timedelta(days=days))])
            if old:
                count = len(old)
                old.with_context(ict_retention_purge=True).unlink()
                self.env['ict.audit.log'].log('purge', summary=_("Purged %(n)s audit entries older than %(d)s days",
                                                                 n=count, d=days))

    def _purge(self, now):
        self.ensure_one()
        Event = self.env['ict.event'].sudo()
        Tx = self.env['ict.transaction'].sudo()
        counts = {'raw': 0, 'events': 0, 'transactions': 0, 'runs': 0}
        if self.payload_retention_days > 0:
            raw = Event.search([('integration_id', '=', self.id), ('raw_payload', '!=', False),
                                ('received_at', '<', now - timedelta(days=self.payload_retention_days))])
            raw.write({'raw_payload': False})
            counts['raw'] = len(raw)
        open_tx = [('status', 'in', ('pending', 'running', 'failed'))]
        if self.event_retention_days > 0:
            events = Event.search([('integration_id', '=', self.id),
                                   ('received_at', '<', now - timedelta(days=self.event_retention_days)),
                                   ('state', 'in', ('processed', 'ignored', 'dead'))])
            counts['events'] = len(events)
            events.unlink()
        if self.transaction_retention_days > 0:
            txs = Tx.search([('integration_id', '=', self.id),
                             ('create_date', '<', now - timedelta(days=self.transaction_retention_days)),
                             '!', ('status', 'in', open_tx[0][2]), ('event_ids', '=', False)])
            counts['transactions'] = len(txs)
            txs.unlink()
        if self.reconciliation_retention_days > 0:
            runs = self.env['ict.reconciliation'].sudo().search([
                ('integration_id', '=', self.id),
                ('create_date', '<', now - timedelta(days=self.reconciliation_retention_days))])
            counts['runs'] = len(runs)
            runs.unlink()
        return counts
