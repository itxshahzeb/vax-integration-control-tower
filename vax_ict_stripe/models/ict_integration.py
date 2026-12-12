from odoo import fields, models


class IctIntegration(models.Model):
    _inherit = 'ict.integration'

    stripe_provider_ids = fields.Many2many(
        'payment.provider', string="Odoo payment providers",
        help="Odoo payment transactions of these providers are compared with Stripe. "
             "Empty: providers with the code 'stripe'.")
    stripe_api_version = fields.Char(
        "Stripe-Version", help="Optional. Empty uses the API version set on the Stripe account.")
    stripe_signature_tolerance = fields.Integer("Signature tolerance (s)", default=300,
                                                help="Reject webhooks signed longer ago than this (replay protection).")
    stripe_reference_metadata_key = fields.Char(
        "Metadata key with the Odoo reference",
        help="When payments are not created by Odoo's Stripe provider, the metadata key holding the Odoo "
             "payment reference. The description is always tried.")
    stripe_account_name = fields.Char("Stripe account", readonly=True)
