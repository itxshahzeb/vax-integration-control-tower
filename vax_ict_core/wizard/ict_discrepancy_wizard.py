from odoo import fields, models


class IctDiscrepancyWizard(models.TransientModel):
    _name = 'ict.discrepancy.wizard'
    _description = "Resolve or ignore differences"

    line_ids = fields.Many2many('ict.reconciliation.line', required=True)
    decision = fields.Selection([('resolved', "Resolve"), ('ignored', "Ignore")], required=True)
    note = fields.Text(required=True)

    def action_confirm(self):
        self.ensure_one()
        self.line_ids._decide(self.decision, self.note)
        return {'type': 'ir.actions.act_window_close'}
