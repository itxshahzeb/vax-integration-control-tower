from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..services import crypto


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    ict_audit_retention_days = fields.Integer(
        "Audit retention (days)", config_parameter='vax_ict_core.audit_retention_days', default=730,
        help="0 keeps audit entries forever.")
    ict_encryption_configured = fields.Boolean(compute='_compute_ict_encryption_configured')

    # In 16 the settings onchange only computes fields that depend on something.
    @api.depends('company_id')
    def _compute_ict_encryption_configured(self):
        for rec in self:
            rec.ict_encryption_configured = crypto.is_configured()

    def action_ict_reencrypt_credentials(self):
        """Re-encrypt every credential with the primary key (after a key rotation)."""
        if not self.env.user.has_group('vax_ict_core.group_ict_admin'):
            raise AccessError(_("Only Integration administrators can rotate the encryption key."))
        if not crypto.is_configured():
            raise UserError(_("No encryption key is configured."))
        creds = self.env['ict.credential'].sudo().search([('ciphertext', '!=', False)])
        for cred in creds:
            cred.ciphertext = crypto.rotate(cred.ciphertext)
        self.env['ict.audit.log'].log('credential_rotate', summary=_("%s credentials re-encrypted", len(creds)))
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'type': 'success', 'message': _("%s credentials re-encrypted.", len(creds))},
        }
