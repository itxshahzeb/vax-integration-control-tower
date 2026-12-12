import logging

from markupsafe import Markup, escape

from odoo import _, api, fields, models

from .ict_incident import SEVERITIES, SEVERITY_RANK

_logger = logging.getLogger(__name__)

TRIGGERS = [
    ('dead_letter', "Transaction dead-lettered"),
    ('auth_failure', "Authentication / authorization failure"),
    ('health_down', "Connector down"),
    ('failure_rate', "Failure rate above threshold"),
    ('discrepancy_threshold', "Reconciliation differences"),
]


class IctAlertRule(models.Model):
    """When a trigger fires: which severity, and who is told how. A rule on an
    integration overrides the company-wide rules of the same trigger."""
    _name = 'ict.alert.rule'
    _description = "Alert rule"
    _inherit = ['ict.audited.mixin']
    _order = 'trigger_type, integration_id, id'

    name = fields.Char(required=True, translate=True)
    integration_id = fields.Many2one('ict.integration', ondelete='cascade', index=True,
                                     help="Empty: applies to every integration of the company.")
    company_id = fields.Many2one('res.company', index=True, help="Empty: every company.")
    trigger_type = fields.Selection(TRIGGERS, required=True)
    threshold = fields.Float(help="Fires when the measured value is at least this: differences for "
                                  "reconciliation, % for failure rate. Ignored for the other triggers.")
    severity = fields.Selection(SEVERITIES, default='medium', required=True)
    active = fields.Boolean(default=True)
    notification_policy = fields.Selection(
        [('activity', "Activity for the owner"), ('email', "Email to recipients"), ('both', "Both"),
         ('none', "Incident only")], default='activity', required=True)
    recipient_ids = fields.Many2many('res.users', string="Recipients", domain="[('share', '=', False)]",
                                     help="Email recipients. The integration owner always gets the activity.")
    log_ids = fields.One2many('ict.alert.log', 'rule_id', string="History")

    @api.model
    def _trigger(self, trigger_type, integration, title, details='', value=None, transaction=None,
                 reconciliation=None, default_severity='medium', dedup_suffix=''):
        """Raise (or add to) the incident for this trigger. Returns the incident or None."""
        Rule = self.sudo()
        base = [('trigger_type', '=', trigger_type), ('active', '=', True),
                ('company_id', 'in', (integration.company_id.id, False))]
        rules = Rule.search(base + [('integration_id', '=', integration.id)]) or \
            Rule.search(base + [('integration_id', '=', False)])
        if rules:
            rules = rules.filtered(lambda r: value is None or r.threshold <= 0 or value >= r.threshold)
            if not rules:
                return None  # rules exist but the threshold is not reached
            severity = max(rules.mapped('severity'), key=SEVERITY_RANK.get)
        else:
            severity = default_severity
        # Degraded and down are two levels of the same problem: one incident, escalated.
        family = 'health' if trigger_type in ('health_down', 'failure_rate') else trigger_type
        # Rejected credentials are one problem per integration, whatever call hit them.
        suffix = '' if trigger_type == 'auth_failure' else (dedup_suffix or '')
        dedup_key = '%s:%s:%s' % (integration.id, family, suffix)
        incident, created = self.env['ict.incident']._raise(
            integration, dedup_key, title, severity=severity, details=details, transaction=transaction,
            reconciliation=reconciliation, source=trigger_type)
        if created:
            for rule in rules:
                rule._notify(incident)
        return incident

    def _notify(self, incident):
        self.ensure_one()
        Log = self.env['ict.alert.log'].sudo()
        if self.notification_policy in ('email', 'both') and self.recipient_ids:
            try:
                body = Markup("<p><b>%s</b></p><p>%s</p>") % (escape(incident.title), escape(incident.details or ''))
                incident.sudo().message_post(
                    body=body, subject=_("[%(sev)s] %(title)s", sev=incident.severity.upper(), title=incident.title),
                    partner_ids=self.recipient_ids.partner_id.ids, subtype_xmlid='mail.mt_comment',
                    message_type='notification')
                state, error = 'sent', False
            except Exception as exc:  # noqa: BLE001 - a mail failure must not block the incident
                _logger.exception("ICT alert email failed for rule %s", self.id)
                state, error = 'failed', type(exc).__name__
            Log.create([{'rule_id': self.id, 'incident_id': incident.id, 'recipient_id': user.id,
                         'channel': 'email', 'state': state, 'error_message': error}
                        for user in self.recipient_ids])
        if self.notification_policy in ('activity', 'both') and incident.owner_id:
            Log.create({'rule_id': self.id, 'incident_id': incident.id, 'recipient_id': incident.owner_id.id,
                        'channel': 'activity', 'state': 'sent'})


class IctAlertLog(models.Model):
    _name = 'ict.alert.log'
    _description = "Alert history"
    _order = 'sent_at desc, id desc'

    rule_id = fields.Many2one('ict.alert.rule', ondelete='cascade', index=True)
    incident_id = fields.Many2one('ict.incident', ondelete='cascade', index=True)
    company_id = fields.Many2one(related='incident_id.company_id', store=True, index=True)
    recipient_id = fields.Many2one('res.users')
    channel = fields.Selection([('activity', "Activity"), ('email', "Email")], required=True)
    state = fields.Selection([('sent', "Sent"), ('failed', "Failed")], required=True)
    sent_at = fields.Datetime(default=fields.Datetime.now)
    error_message = fields.Char()
