from odoo import fields, models


class VaxShopifyRefund(models.Model):
    """A Shopify refund, linked to the imported order. Recorded only: no credit
    note or payment is created in Odoo."""
    _name = 'vax.shopify.refund'
    _description = "Shopify refund"
    _order = 'refunded_at desc, id desc'

    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    order_id = fields.Many2one('sale.order', required=True, ondelete='cascade', index=True)
    shopify_refund_id = fields.Char(required=True, index=True)
    amount = fields.Monetary(currency_field='currency_id')
    currency_id = fields.Many2one(related='order_id.currency_id', store=True)
    refunded_at = fields.Datetime()
    note = fields.Char()

    _refund_unique = models.Constraint('UNIQUE(integration_id, shopify_refund_id)',
                                       "This Shopify refund is already recorded.")
