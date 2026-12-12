from odoo import _, api, fields, models


class IctRecoveryWizard(models.TransientModel):
    _name = 'ict.recovery.wizard'
    _description = "Retry or replay transactions"

    transaction_ids = fields.Many2many('ict.transaction', required=True)
    mode = fields.Selection([('retry', "Retry"), ('replay', "Replay")], required=True, default='retry')
    reason = fields.Text(required=True)
    needs_approval = fields.Boolean(compute='_compute_needs_approval')
    attempts_summary = fields.Text(compute='_compute_attempts_summary')

    @api.depends('mode')
    def _compute_needs_approval(self):
        is_manager = self.env.user.has_group('vax_ict_core.group_ict_manager')
        for wiz in self:
            wiz.needs_approval = wiz.mode == 'replay' and not is_manager

    @api.depends('transaction_ids')
    def _compute_attempts_summary(self):
        for wiz in self:
            lines = []
            for tx in wiz.transaction_ids:
                lines.append('%s: %s, %s attempt(s)%s' % (
                    tx.name, dict(tx._fields['status'].selection)[tx.status], tx.attempt_count,
                    tx.safe_error_message and ' — %s' % tx.safe_error_message[:120] or ''))
            wiz.attempts_summary = '\n'.join(lines)

    def action_confirm(self):
        self.ensure_one()
        jobs = self.transaction_ids._request_recovery(self.mode, self.reason)
        waiting = jobs.filtered(lambda j: j.state == 'awaiting_approval')
        message = _("%s job(s) queued.", len(jobs) - len(waiting))
        if waiting:
            message += ' ' + _("%s replay(s) wait for a manager's approval.", len(waiting))
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'type': 'success', 'message': message, 'next': {'type': 'ir.actions.act_window_close'}},
        }
