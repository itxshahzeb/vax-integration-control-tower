import json
import logging
import time
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..services import reconcile as engine
from ..services.errors import IctError, classify_exception
from ..services.sanitize import sanitize

_logger = logging.getLogger(__name__)

RUN_STATES = [('draft', "Draft"), ('running', "Running"), ('done', "Done"), ('partial', "Partial"),
              ('failed', "Failed")]
LINE_STATES = [('matched', "Matched"), ('open', "To review"), ('resolved', "Resolved"), ('ignored', "Ignored")]


class IctReconciliation(models.Model):
    _name = 'ict.reconciliation'
    _description = "Reconciliation run"
    _inherit = ['mail.thread']
    _order = 'id desc'
    _check_company_auto = True

    name = fields.Char(compute='_compute_name', store=True)
    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    date_from = fields.Datetime("From", required=True)
    date_to = fields.Datetime("To", required=True, default=fields.Datetime.now)
    state = fields.Selection(RUN_STATES, default='draft', required=True, tracking=True, index=True)
    trigger = fields.Selection([('manual', "Manual"), ('scheduled', "Scheduled")], default='manual', required=True)
    triggered_by_id = fields.Many2one('res.users', readonly=True)
    started_at = fields.Datetime(readonly=True)
    finished_at = fields.Datetime(readonly=True)
    duration_ms = fields.Integer("Duration (ms)", readonly=True)
    source_count = fields.Integer("Provider records", readonly=True)
    odoo_count = fields.Integer("Odoo records", readonly=True)
    matched_count = fields.Integer("Matched", readonly=True)
    discrepancy_count = fields.Integer("Differences", readonly=True)
    open_count = fields.Integer("To review", compute='_compute_open_count')
    match_rate = fields.Float("Match rate (%)", readonly=True, group_operator='avg')
    parameters_json = fields.Text("Parameters", readonly=True)
    error_message = fields.Text(readonly=True)
    line_ids = fields.One2many('ict.reconciliation.line', 'reconciliation_id', string="Lines")

    @api.depends('integration_id.name', 'date_from', 'date_to')
    def _compute_name(self):
        for run in self:
            run.name = run.integration_id and '%s · %s → %s' % (
                run.integration_id.name,
                run.date_from and fields.Datetime.context_timestamp(run, run.date_from).date() or '?',
                run.date_to and fields.Datetime.context_timestamp(run, run.date_to).date() or '?',
            ) or _("New reconciliation")

    @api.depends('line_ids.state')
    def _compute_open_count(self):
        groups = self.env['ict.reconciliation.line']._read_group(
            [('reconciliation_id', 'in', self.ids), ('state', '=', 'open')],
            ['reconciliation_id'], ['reconciliation_id'], lazy=False)
        counts = {g['reconciliation_id'][0]: g['__count'] for g in groups}
        for run in self:
            run.open_count = counts.get(run.id, 0)

    @api.constrains('date_from', 'date_to')
    def _check_dates(self):
        for run in self:
            if run.date_from >= run.date_to:
                raise ValidationError(_("The start must be before the end."))
            if (run.date_to - run.date_from).days > 366:
                raise ValidationError(_("Reconcile at most one year at a time."))

    def action_run(self):
        for run in self:
            if run.state == 'running':
                raise UserError(_("This reconciliation is already running."))
            run._run()
        return True

    def _run(self):
        self.ensure_one()
        run = self.sudo()
        integration = run.integration_id
        run.line_ids.unlink()
        run.write({'state': 'running', 'started_at': fields.Datetime.now(), 'triggered_by_id': self.env.uid,
                   'error_message': False})
        started = time.monotonic()
        try:
            service = integration._get_service()
            external = service.fetch_external_records(run.date_from, run.date_to)
            odoo = service.fetch_odoo_records(run.date_from, run.date_to)
            compare_fields = service.reconciliation_fields()
            results = engine.reconcile(external, odoo, compare_fields)
        except Exception as exc:  # noqa: BLE001
            err = classify_exception(exc)
            if not isinstance(exc, IctError):
                _logger.exception("ICT reconciliation %s failed", run.id)
            run.write({'state': 'failed', 'error_message': err.message, 'finished_at': fields.Datetime.now(),
                       'duration_ms': int((time.monotonic() - started) * 1000)})
            self.env['ict.audit.log'].log('reconciliation', run, _("Reconciliation failed: %s", err.message))
            return False

        run._create_lines(results)
        matched = sum(1 for r in results if r['type'] == engine.MATCHED)
        differences = len(results) - matched
        truncated = getattr(service, 'truncated', False)
        run.write({
            'state': 'partial' if truncated else 'done',
            'finished_at': fields.Datetime.now(),
            'duration_ms': int((time.monotonic() - started) * 1000),
            'source_count': len(external),
            'odoo_count': len(odoo),
            'matched_count': matched,
            'discrepancy_count': differences,
            'match_rate': round(100.0 * matched / len(results), 1) if results else 100.0,
            'parameters_json': json.dumps({
                'date_from': str(run.date_from), 'date_to': str(run.date_to), 'compare_fields': compare_fields,
                'truncated': truncated,
            }),
            'error_message': _("The provider returned more records than one run reads; narrow the period.")
            if truncated else False,
        })
        self.env['ict.audit.log'].log('reconciliation', run, _("%(m)s matched, %(d)s differences",
                                                              m=matched, d=differences))
        if differences:
            self.env['ict.alert.rule']._trigger(
                'discrepancy_threshold', integration, value=differences,
                title=_("%(name)s: %(n)s reconciliation differences", name=integration.name, n=differences),
                details=run.name, default_severity='medium', reconciliation=run)
        return True

    def _create_lines(self, results):
        Currency = self.env['res.currency'].with_context(active_test=False)
        currencies = {}
        Tx = self.env['ict.transaction'].sudo()
        integration = self.integration_id

        def currency_of(code):
            if not code:
                return False
            code = code.upper()
            if code not in currencies:
                currencies[code] = Currency.search([('name', '=', code)], limit=1).id
            return currencies[code]

        vals_list = []
        for res in results:
            ext, odoo = res['external'] or {}, res['odoo'] or {}
            external_id = str(ext.get('key') or odoo.get('key') or '')
            tx = Tx.search([('integration_id', '=', integration.id), ('external_id', '=', external_id)],
                           order='id desc', limit=1) if external_id else Tx
            vals_list.append({
                'reconciliation_id': self.id,
                'external_id': external_id,
                'external_reference': ext.get('secondary_key') or odoo.get('secondary_key'),
                'odoo_model': odoo.get('odoo_model'),
                'odoo_res_id': odoo.get('odoo_res_id'),
                'odoo_record_name': odoo.get('name'),
                'discrepancy_type': res['type'],
                'external_values': json.dumps(sanitize(self._public(ext)), default=str, indent=2, sort_keys=True) if ext else False,
                'odoo_values': json.dumps(self._public(odoo), default=str, indent=2, sort_keys=True) if odoo else False,
                'differences': '\n'.join('%s: %s ≠ %s' % d for d in res['differences']),
                'difference_amount': res['difference_amount'],
                'currency_id': currency_of(ext.get('currency') or odoo.get('currency')),
                'record_date': ext.get('date') or odoo.get('date'),
                'state': 'matched' if res['type'] == engine.MATCHED else 'open',
                'transaction_id': tx.id,
            })
        self.env['ict.reconciliation.line'].sudo().create(vals_list)

    @staticmethod
    def _public(record):
        values = {k: record.get(k) for k in ('key', 'secondary_key', 'amount', 'currency', 'status', 'date')}
        values.update(record.get('values') or {})
        return values

    def action_view_open(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _("Differences"), 'res_model': 'ict.reconciliation.line',
            'view_mode': 'tree,form', 'domain': [('reconciliation_id', '=', self.id), ('state', '!=', 'matched')],
            'context': {'search_default_open': 1},
        }

    @api.model
    def _run_scheduled(self, integration, days=1):
        now = fields.Datetime.now()
        run = self.sudo().create({'integration_id': integration.id, 'trigger': 'scheduled',
                                  'date_from': now - timedelta(days=days), 'date_to': now})
        run._run()
        return run


class IctReconciliationLine(models.Model):
    _name = 'ict.reconciliation.line'
    _description = "Reconciliation result"
    _order = 'state_sequence, discrepancy_type, id'
    _rec_name = 'external_id'

    reconciliation_id = fields.Many2one('ict.reconciliation', required=True, ondelete='cascade', index=True)
    integration_id = fields.Many2one(related='reconciliation_id.integration_id', store=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    external_id = fields.Char("External ID", index=True)
    external_reference = fields.Char("Reference")
    odoo_model = fields.Char("Odoo model")
    odoo_res_id = fields.Many2oneReference("Odoo record ID", model_field='odoo_model')
    odoo_record_name = fields.Char("Odoo record")
    discrepancy_type = fields.Selection(engine.DISCREPANCY_TYPES, string="Result", required=True, index=True)
    external_values = fields.Text("Provider values")
    odoo_values = fields.Text("Odoo values")
    differences = fields.Text()
    difference_amount = fields.Monetary(currency_field='currency_id')
    currency_id = fields.Many2one('res.currency')
    record_date = fields.Datetime("Record date")
    state = fields.Selection(LINE_STATES, default='open', required=True, index=True)
    state_sequence = fields.Integer(compute='_compute_state_sequence', store=True)
    owner_id = fields.Many2one('res.users', string="Owner")
    resolution_note = fields.Text(readonly=True)
    decided_by_id = fields.Many2one('res.users', string="Decided by", readonly=True)
    decided_at = fields.Datetime(readonly=True)
    transaction_id = fields.Many2one('ict.transaction', ondelete='set null', index=True)
    age_days = fields.Integer("Age (days)", compute='_compute_age_days')

    @api.depends('state')
    def _compute_state_sequence(self):
        order = {'open': 0, 'resolved': 1, 'ignored': 2, 'matched': 3}
        for line in self:
            line.state_sequence = order.get(line.state, 9)

    def _compute_age_days(self):
        now = fields.Datetime.now()
        for line in self:
            line.age_days = (now - line.create_date).days if line.create_date else 0

    def _decide(self, decision, note):
        if not self.env.user.has_group('vax_ict_core.group_ict_operator'):
            raise UserError(_("Only Integration operators can decide on differences."))
        if not (note or '').strip():
            raise UserError(_("A note is required."))
        for line in self:
            if line.state != 'open':
                raise UserError(_("Only differences to review can be resolved or ignored."))
        self.sudo().write({'state': decision, 'resolution_note': note, 'decided_by_id': self.env.uid,
                           'decided_at': fields.Datetime.now()})
        for line in self:
            self.env['ict.audit.log'].log(
                'discrepancy', line, _("%(d)s %(t)s %(id)s: %(note)s", d=decision.capitalize(),
                                       t=line.discrepancy_type, id=line.external_id, note=note),
                integration=line.integration_id)

    def action_resolve(self):
        return self._open_wizard('resolved')

    def action_ignore(self):
        return self._open_wizard('ignored')

    def _open_wizard(self, decision):
        return {
            'type': 'ir.actions.act_window', 'res_model': 'ict.discrepancy.wizard', 'view_mode': 'form',
            'target': 'new', 'name': _("Resolve") if decision == 'resolved' else _("Ignore"),
            'context': {'default_line_ids': self.ids, 'default_decision': decision},
        }

    def action_open_odoo_record(self):
        self.ensure_one()
        if not self.odoo_model or not self.odoo_res_id:
            raise UserError(_("No Odoo record on this line."))
        return {'type': 'ir.actions.act_window', 'res_model': self.odoo_model, 'res_id': self.odoo_res_id,
                'view_mode': 'form'}
