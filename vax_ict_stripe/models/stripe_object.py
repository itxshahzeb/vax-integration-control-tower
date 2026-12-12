from odoo import _, api, fields, models
from odoo.exceptions import UserError

OBJECT_TYPES = [
    ('payment_intent', "Payment"),
    ('refund', "Refund"),
    ('dispute', "Dispute"),
    ('payout', "Payout"),
]


class VaxStripeObject(models.Model):
    """A Stripe object as last seen by the connector. Payments, refunds,
    disputes and payouts stay separate; gross, fee and net come from the
    Stripe balance transaction. Read-only: nothing is posted to accounting."""
    _name = 'vax.stripe.object'
    _description = "Stripe record"
    _order = 'stripe_created_at desc, id desc'
    _rec_name = 'stripe_id'

    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    object_type = fields.Selection(OBJECT_TYPES, required=True, index=True)
    stripe_id = fields.Char("Stripe ID", required=True, index=True)
    payment_intent_id = fields.Char("Payment intent", index=True)
    charge_id = fields.Char("Charge")
    balance_transaction_id = fields.Char("Balance transaction")
    status = fields.Char()
    currency_code = fields.Char("Currency code")
    currency_id = fields.Many2one('res.currency', compute='_compute_currency_id', store=True)
    amount = fields.Monetary("Gross", currency_field='currency_id')
    fee = fields.Monetary(currency_field='currency_id')
    net = fields.Monetary(currency_field='currency_id')
    settlement_currency_code = fields.Char("Settlement currency",
                                           help="Currency of fee and net when Stripe converted the payment.")
    description = fields.Char()
    reference = fields.Char("Odoo reference", index=True)
    stripe_created_at = fields.Datetime("Created in Stripe", index=True)
    arrival_date = fields.Date("Payout arrival")
    livemode = fields.Boolean()
    last_event_type = fields.Char()
    payment_transaction_id = fields.Many2one('payment.transaction', "Odoo payment", index=True, ondelete='set null')
    matched = fields.Boolean(compute='_compute_matched', store=True)

    _sql_constraints = [
        ('stripe_unique', 'UNIQUE(integration_id, stripe_id)',
         "This Stripe object is already stored."),
    ]

    @api.depends('currency_code')
    def _compute_currency_id(self):
        Currency = self.env['res.currency'].with_context(active_test=False)
        for rec in self:
            rec.currency_id = rec.currency_code and Currency.search(
                [('name', '=', rec.currency_code.upper())], limit=1)

    @api.depends('payment_transaction_id')
    def _compute_matched(self):
        for rec in self:
            rec.matched = bool(rec.payment_transaction_id)

    def action_open_payment(self):
        self.ensure_one()
        if not self.payment_transaction_id:
            raise UserError(_("No Odoo payment transaction is matched."))
        return {'type': 'ir.actions.act_window', 'res_model': 'payment.transaction',
                'res_id': self.payment_transaction_id.id, 'view_mode': 'form'}
