import uuid

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

ACTIONS = [
    ('create', "Created"),
    ('update', "Updated"),
    ('archive', "Archived"),
    ('delete', "Deleted"),
    ('credential', "Credential set"),
    ('credential_rotate', "Credentials re-encrypted"),
    ('connection_test', "Connection test"),
    ('state', "State changed"),
    ('retry', "Retry requested"),
    ('replay', "Replay requested"),
    ('replay_approve', "Replay approved"),
    ('cancel', "Job cancelled"),
    ('mapping', "Mapping changed"),
    ('reconciliation', "Reconciliation run"),
    ('discrepancy', "Discrepancy decision"),
    ('incident', "Incident transition"),
    ('export', "Export"),
    ('purge', "Retention purge"),
]


class IctAuditLog(models.Model):
    """Append-only audit trail. Rows are written with sudo by the code paths
    being audited; nobody, not even administrators, can edit or delete them
    through the ORM. Only the retention purge removes old rows."""
    _name = 'ict.audit.log'
    _description = "Integration audit log"
    _order = 'timestamp desc, id desc'
    _rec_name = 'action'

    company_id = fields.Many2one('res.company', required=True, index=True, readonly=True)
    integration_id = fields.Many2one('ict.integration', index=True, readonly=True, ondelete='set null')
    user_id = fields.Many2one('res.users', string="User", readonly=True, ondelete='set null')
    action = fields.Selection(ACTIONS, required=True, readonly=True, index=True)
    model_name = fields.Char("Model", readonly=True)
    record_id = fields.Integer("Record ID", readonly=True)
    timestamp = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True, index=True)
    safe_change_summary = fields.Text("Change", readonly=True)
    correlation_id = fields.Char(readonly=True, index=True)

    @api.model
    def log(self, action, records=None, summary='', integration=None, company=None, correlation_id=None):
        """Write one audit row per record (or one row when ``records`` is empty)."""
        vals_list = []
        targets = records if records else [None]
        for record in targets:
            integ = integration or (record if record is not None and record._name == 'ict.integration' else
                                    getattr(record, 'integration_id', None))
            comp = company or (integ.company_id if integ else None) or \
                (getattr(record, 'company_id', None) if record is not None else None) or self.env.company
            vals_list.append({
                'company_id': comp.id,
                'integration_id': integ.id if integ else False,
                'user_id': self.env.uid,
                'action': action,
                'model_name': record._name if record is not None else False,
                'record_id': record.id if record is not None else 0,
                'safe_change_summary': summary,
                'correlation_id': correlation_id or str(uuid.uuid4()),
            })
        return self.sudo().with_context(ict_audit_write=True).create(vals_list)

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.context.get('ict_audit_write'):
            raise AccessError(_("Audit entries are written by the system only."))
        return super().create(vals_list)

    def write(self, vals):
        raise AccessError(_("Audit entries cannot be changed."))

    def unlink(self):
        if not self.env.context.get('ict_retention_purge') or not self.env.su:
            raise AccessError(_("Audit entries cannot be deleted."))
        return super().unlink()


class IctAuditedMixin(models.AbstractModel):
    """Logs create / changed field names / archive / delete. Values are not
    stored, so nothing sensitive reaches the audit log."""
    _name = 'ict.audited.mixin'
    _description = "Audited configuration"

    _ict_audit_action = 'update'

    def _ict_audit_summary(self, vals):
        labels = []
        for name in sorted(vals):
            field = self._fields.get(name)
            labels.append(field.string if field else name)
        return _("Changed: %s", ", ".join(labels))

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        self.env['ict.audit.log'].log('create', records, _("Created %s", self._description))
        return records

    def write(self, vals):
        res = super().write(vals)
        if vals and not self.env.context.get('ict_no_audit'):
            action = 'archive' if set(vals) == {'active'} else self._ict_audit_action
            self.env['ict.audit.log'].log(action, self, self._ict_audit_summary(vals))
        return res

    def unlink(self):
        self.env['ict.audit.log'].log('delete', self, _("Deleted %s", self._description))
        return super().unlink()
