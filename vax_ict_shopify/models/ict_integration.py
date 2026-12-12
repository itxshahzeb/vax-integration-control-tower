from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.vax_ict_core.services.errors import IctError

from ..services.shopify import DEFAULT_API_VERSION


class IctIntegration(models.Model):
    _inherit = 'ict.integration'

    shopify_shop_domain = fields.Char("Shop domain", help="e.g. my-store.myshopify.com")
    shopify_api_version = fields.Char("Admin API version", default=DEFAULT_API_VERSION,
                                      help="Pinned Shopify API version (YYYY-MM). Upgrade it deliberately after "
                                           "testing; Shopify supports each version for about a year.")
    shopify_charges_product_id = fields.Many2one(
        'product.product', "Shipping / tax product",
        default=lambda self: self.env.ref('vax_ict_shopify.product_shopify_charges', raise_if_not_found=False),
        help="Service product used for shipping, tax and rounding lines.")
    shopify_fallback_product_id = fields.Many2one(
        'product.product', "Product for unknown SKUs",
        help="Used when a line's SKU matches no Odoo product. Empty: the order fails with a validation error "
             "so the product can be mapped and the order retried.")
    shopify_create_customers = fields.Boolean("Create missing customers", default=True)
    shopify_confirm_paid = fields.Boolean("Confirm paid orders", help="Confirm the quotation when Shopify reports "
                                                                     "it paid.")
    shopify_cancel_policy = fields.Selection(
        [('record', "Record the cancellation only"), ('cancel_quotation', "Cancel quotations")],
        "On cancellation", default='record', required=True,
        help="Confirmed orders are never cancelled automatically; reconciliation flags them for review.")

    def _shopify_check(self):
        if not self.shopify_shop_domain:
            raise UserError(_("Set the shop domain first."))

    def action_shopify_register_webhooks(self):
        self.ensure_one()
        self._shopify_check()
        try:
            message = self._get_service().register_webhooks()
        except IctError as err:
            # re-raised as a plain UserError: the web client shows it as a warning, not a crash
            raise UserError(err.message) from err
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'title': _("Shopify webhooks"), 'message': message, 'type': 'success'},
        }
