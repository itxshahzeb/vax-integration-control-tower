from odoo import _, api, fields, models
from odoo.exceptions import UserError


class IctCredentialWizard(models.TransientModel):
    """Enter secrets. Values are encrypted and the wizard row is cleared at once;
    nothing is shown back."""
    _name = 'ict.credential.wizard'
    _description = "Set integration credentials"

    integration_id = fields.Many2one('ict.integration', required=True)
    line_ids = fields.One2many('ict.credential.wizard.line', 'wizard_id')

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        integration = self.env['ict.integration'].browse(res.get('integration_id'))
        if integration and 'line_ids' in fields_list:
            integration._ensure_credentials()
            res['line_ids'] = [(0, 0, {'key': c.key, 'label': c.label or c.key, 'is_set': c.is_set})
                               for c in integration.credential_ids]
        return res

    def action_save(self):
        self.ensure_one()
        lines = self.line_ids.filtered('value')
        if not lines:
            raise UserError(_("Enter at least one value. Empty fields keep the stored value."))
        for line in lines:
            self.integration_id._set_credential(line.key, line.value)
        self.line_ids.write({'value': False})
        return {'type': 'ir.actions.act_window_close'}


class IctCredentialWizardLine(models.TransientModel):
    _name = 'ict.credential.wizard.line'
    _description = "Credential value"

    wizard_id = fields.Many2one('ict.credential.wizard', required=True, ondelete='cascade')
    key = fields.Char(required=True)
    label = fields.Char(readonly=True)
    is_set = fields.Boolean("Stored", readonly=True)
    value = fields.Char("New value")
