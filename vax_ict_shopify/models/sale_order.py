from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    vax_ict_integration_id = fields.Many2one('ict.integration', "Shopify integration", copy=False, index=True,
                                             readonly=True)
    vax_shopify_order_id = fields.Char("Shopify order ID", copy=False, readonly=True, index=True)
    vax_shopify_order_name = fields.Char("Shopify order", copy=False, readonly=True)
    vax_shopify_created_at = fields.Datetime("Created in Shopify", copy=False, readonly=True, index=True)
    vax_shopify_updated_at = fields.Char(copy=False, readonly=True)
    vax_shopify_financial_status = fields.Char("Shopify payment status", copy=False, readonly=True)
    vax_shopify_fulfillment_status = fields.Char("Shopify fulfillment status", copy=False, readonly=True)
    vax_shopify_cancelled = fields.Boolean("Cancelled in Shopify", copy=False, readonly=True)
    vax_shopify_total = fields.Monetary("Shopify total", copy=False, readonly=True)
    vax_shopify_refund_ids = fields.One2many('vax.shopify.refund', 'order_id', string="Shopify refunds")
    vax_shopify_refunded_amount = fields.Monetary("Refunded in Shopify", compute='_compute_vax_shopify_refunded',
                                                  store=True)

    _sql_constraints = [
        ('vax_shopify_order_unique', 'UNIQUE(vax_ict_integration_id, vax_shopify_order_id)',
         "This Shopify order is already imported for this integration."),
    ]

    @api.depends('vax_shopify_refund_ids.amount')
    def _compute_vax_shopify_refunded(self):
        for order in self:
            order.vax_shopify_refunded_amount = sum(order.vax_shopify_refund_ids.mapped('amount'))
