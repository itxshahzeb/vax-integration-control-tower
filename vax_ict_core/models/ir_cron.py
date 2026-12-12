from odoo import models


class IrCron(models.Model):
    _inherit = 'ir.cron'

    def _commit_progress(self, processed=0, *, remaining=None, deactivate=False):
        """Backport of the Odoo 19 ``ir.cron._commit_progress`` API on top of
        Odoo 18's ``_notify_progress``: add ``processed`` to the done count,
        commit, and return the remaining run time in seconds (Odoo 18 has no
        per-run time budget, so this is always infinite).

        Outside of a cron run it just commits, like in Odoo 19."""
        progress = self.env['ir.cron.progress'].sudo().browse(self.env.context.get('ir_cron_progress_id'))
        if progress:
            assert processed >= 0, 'processed must be positive'
            assert (remaining or 0) >= 0, "remaining must be positive"
            if remaining is None:
                remaining = max(progress.remaining - processed, 0)
            vals = {'remaining': remaining, 'done': progress.done + processed}
            if deactivate:
                vals['deactivate'] = True
            progress.write(vals)
        self.env.cr.commit()
        return float('inf')
