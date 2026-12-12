from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

SEVERITIES = [('low', "Low"), ('medium', "Medium"), ('high', "High"), ('critical', "Critical")]
SEVERITY_RANK = {'low': 0, 'medium': 1, 'high': 2, 'critical': 3}
DUE_DAYS = {'low': 7, 'medium': 3, 'high': 1, 'critical': 0}
STATES = [
    ('new', "New"),
    ('assigned', "Assigned"),
    ('investigating', "Investigating"),
    ('waiting', "Waiting"),
    ('resolved', "Resolved"),
    ('closed', "Closed"),
    ('ignored', "Ignored"),
]
OPEN_STATES = ('new', 'assigned', 'investigating', 'waiting')


class IctIncident(models.Model):
    _name = 'ict.incident'
    _description = "Integration incident"
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'severity_rank desc, create_date desc, id desc'
    _rec_name = 'title'
    _check_company_auto = True

    title = fields.Char(required=True, tracking=True)
    integration_id = fields.Many2one('ict.integration', ondelete='set null', index=True, check_company=True)
    company_id = fields.Many2one('res.company', required=True, index=True,
                                 default=lambda self: self.env.company)
    severity = fields.Selection(SEVERITIES, default='medium', required=True, tracking=True)
    severity_rank = fields.Integer(compute='_compute_severity_rank', store=True)
    state = fields.Selection(STATES, default='new', required=True, tracking=True, index=True,
                             group_expand='_group_expand_states')
    is_open = fields.Boolean(compute='_compute_is_open', store=True)
    owner_id = fields.Many2one('res.users', string="Owner", tracking=True, domain="[('share', '=', False)]")
    due_date = fields.Date(tracking=True)
    source = fields.Selection([('dead_letter', "Dead-letter"), ('auth_failure', "Authentication"),
                               ('health_down', "Connector down"), ('failure_rate', "Failure rate"),
                               ('discrepancy_threshold', "Reconciliation"), ('manual', "Manual")],
                              default='manual')
    details = fields.Text()
    root_cause = fields.Text(tracking=True)
    resolution_summary = fields.Text(tracking=True)
    dedup_key = fields.Char(index=True, readonly=True, copy=False)
    occurrence_count = fields.Integer(default=1, readonly=True)
    last_occurrence_at = fields.Datetime(default=fields.Datetime.now, readonly=True)
    transaction_ids = fields.Many2many('ict.transaction', string="Transactions")
    reconciliation_id = fields.Many2one('ict.reconciliation', ondelete='set null')
    note_ids = fields.One2many('ict.incident.note', 'incident_id', string="History")
    resolved_at = fields.Datetime(readonly=True, copy=False)
    resolution_hours = fields.Float("Hours to resolve", readonly=True, copy=False, group_operator='avg')
    transaction_count = fields.Integer(compute='_compute_transaction_count')

    @api.depends('severity')
    def _compute_severity_rank(self):
        for inc in self:
            inc.severity_rank = SEVERITY_RANK.get(inc.severity, 0)

    @api.depends('state')
    def _compute_is_open(self):
        for inc in self:
            inc.is_open = inc.state in OPEN_STATES

    def _compute_transaction_count(self):
        for inc in self:
            inc.transaction_count = len(inc.transaction_ids)

    @api.model
    def _group_expand_states(self, states, domain, order):
        return [key for key, _label in STATES if key not in ('closed', 'ignored')]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('integration_id') and not vals.get('company_id'):
                vals['company_id'] = self.env['ict.integration'].browse(vals['integration_id']).company_id.id
            if vals.get('owner_id') and vals.get('state', 'new') == 'new':
                vals['state'] = 'assigned'
            if not vals.get('due_date'):
                vals['due_date'] = fields.Date.context_today(self) + timedelta(
                    days=DUE_DAYS.get(vals.get('severity', 'medium'), 3))
        incidents = super().create(vals_list)
        for inc in incidents:
            inc._add_note('transition', _("Opened (%s)", inc.severity))
            inc._schedule_owner_activity()
        return incidents

    def write(self, vals):
        old_states = {inc.id: inc.state for inc in self}
        if vals.get('owner_id') and 'state' not in vals:
            for inc in self.filtered(lambda i: i.state == 'new'):
                inc.state = 'assigned'
        res = super().write(vals)
        if 'state' in vals:
            for inc in self:
                if old_states.get(inc.id) != inc.state:
                    inc._add_note('transition', _("%(old)s → %(new)s", old=dict(STATES).get(old_states.get(inc.id)),
                                                  new=dict(STATES)[inc.state]))
                    self.env['ict.audit.log'].log('incident', inc, _("State %s", inc.state),
                                                  integration=inc.integration_id, company=inc.company_id)
        if vals.get('owner_id'):
            self._schedule_owner_activity()
        return res

    def _add_note(self, note_type, body):
        self.env['ict.incident.note'].sudo().create([
            {'incident_id': inc.id, 'note_type': note_type, 'body': body, 'author_id': self.env.uid}
            for inc in self])

    def _schedule_owner_activity(self):
        for inc in self.filtered(lambda i: i.owner_id and i.is_open):
            inc.sudo().activity_schedule(
                'mail.mail_activity_data_todo', date_deadline=inc.due_date, user_id=inc.owner_id.id,
                summary=_("Incident: %s", inc.title)[:200])

    # ------------------------------------------------------------------
    # Raising (deduplicated)
    # ------------------------------------------------------------------
    @api.model
    def _raise(self, integration, dedup_key, title, severity='medium', details='', transaction=None,
               reconciliation=None, source='manual'):
        """Return ``(incident, created)``. Repeats of an open incident with the
        same key add an occurrence instead of a new incident."""
        Incident = self.sudo()
        existing = Incident.search([('dedup_key', '=', dedup_key), ('is_open', '=', True),
                                    ('company_id', '=', integration.company_id.id)], limit=1)
        if existing:
            vals = {'occurrence_count': existing.occurrence_count + 1, 'last_occurrence_at': fields.Datetime.now()}
            if transaction:
                vals['transaction_ids'] = [(4, transaction.id)]
            if SEVERITY_RANK[severity] > SEVERITY_RANK[existing.severity]:
                vals.update(severity=severity, title=title[:250], source=source)
            existing.write(vals)
            existing._add_note('occurrence', details or title)
            return existing, False
        incident = Incident.create({
            'title': title[:250],
            'integration_id': integration.id,
            'company_id': integration.company_id.id,
            'severity': severity,
            'details': details,
            'dedup_key': dedup_key,
            'owner_id': integration.owner_id.id,
            'transaction_ids': [(4, transaction.id)] if transaction else [],
            'reconciliation_id': reconciliation.id if reconciliation else False,
            'source': source,
        })
        return incident, True

    @api.model
    def _from_error(self, integration, err, title):
        """Incident for a failure outside a transaction (backfill, scheduled run)."""
        trigger = 'auth_failure' if err.category in ('authentication', 'authorization') else 'dead_letter'
        return self.env['ict.alert.rule']._trigger(trigger, integration, title=title, details=err.message,
                                                   default_severity='high', dedup_suffix='run')

    # ------------------------------------------------------------------
    # Transitions
    # ------------------------------------------------------------------
    def action_assign_to_me(self):
        self.write({'owner_id': self.env.uid})

    def action_investigate(self):
        self.write({'state': 'investigating'})

    def action_wait(self):
        self.write({'state': 'waiting'})

    def action_resolve(self):
        for inc in self:
            if not inc.resolution_summary:
                raise UserError(_("Write a resolution summary before resolving %s.", inc.title))
        now = fields.Datetime.now()
        for inc in self:
            inc.write({'state': 'resolved', 'resolved_at': now,
                       'resolution_hours': round((now - inc.create_date).total_seconds() / 3600.0, 2)})
            inc._add_note('resolution', inc.resolution_summary)
        self.activity_ids.action_feedback(feedback=_("Incident resolved"))

    def action_close(self):
        for inc in self:
            if inc.state != 'resolved':
                raise UserError(_("Resolve the incident before closing it."))
        self.write({'state': 'closed'})

    def action_ignore(self):
        if not self.env.user.has_group('vax_ict_core.group_ict_manager'):
            raise UserError(_("Only Integration managers can ignore incidents."))
        self.write({'state': 'ignored'})
        self.activity_ids.unlink()

    def action_reopen(self):
        self.write({'state': 'investigating', 'resolved_at': False, 'resolution_hours': 0})

    def action_view_transactions(self):
        return {'type': 'ir.actions.act_window', 'name': _("Transactions"), 'res_model': 'ict.transaction',
                'view_mode': 'tree,form', 'domain': [('id', 'in', self.transaction_ids.ids)]}


class IctIncidentNote(models.Model):
    _name = 'ict.incident.note'
    _description = "Incident history"
    _order = 'create_date desc, id desc'

    incident_id = fields.Many2one('ict.incident', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='incident_id.company_id', store=True, index=True)
    author_id = fields.Many2one('res.users', string="Author", default=lambda self: self.env.user)
    body = fields.Text(required=True)
    note_type = fields.Selection([('comment', "Comment"), ('transition', "Transition"),
                                  ('occurrence', "New occurrence"), ('resolution', "Resolution")],
                                 default='comment', required=True)
