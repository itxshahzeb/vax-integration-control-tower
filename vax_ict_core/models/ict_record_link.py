from odoo import api, fields, models


class IctRecordLink(models.Model):
    """Provider identifier ↔ Odoo record. Gives connectors idempotent upserts
    (the unique key stops a retry from creating a second Odoo record)."""
    _name = 'ict.record.link'
    _description = "External record link"
    _order = 'id desc'

    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    external_type = fields.Char(required=True, help="order, customer, product, payment, refund…")
    external_id = fields.Char(required=True, index=True)
    external_reference = fields.Char()
    odoo_model = fields.Char(required=True)
    odoo_res_id = fields.Many2oneReference(model_field='odoo_model', required=True)
    synced_at = fields.Datetime(default=fields.Datetime.now)
    external_updated_at = fields.Char(help="Provider's last update stamp, to skip stale events.")

    _sql_constraints = [
        ('external_unique', 'UNIQUE(integration_id, external_type, external_id)',
         "This provider record is already linked to an Odoo record."),
    ]

    @api.model
    def _find(self, integration, external_type, external_id):
        link = self.sudo().search([('integration_id', '=', integration.id), ('external_type', '=', external_type),
                                   ('external_id', '=', str(external_id))], limit=1)
        if link:
            record = self.env[link.odoo_model].browse(link.odoo_res_id).exists()
            if record:
                return link, record
            link.unlink()  # the Odoo record was deleted; allow it to be recreated
        return self.browse(), None

    @api.model
    def _link(self, integration, external_type, external_id, record, reference=None, updated_at=None):
        link, _rec = self._find(integration, external_type, external_id)
        vals = {'odoo_model': record._name, 'odoo_res_id': record.id, 'synced_at': fields.Datetime.now(),
                'external_reference': reference, 'external_updated_at': updated_at}
        if link:
            link.write(vals)
            return link
        return self.sudo().create(dict(vals, integration_id=integration.id, external_type=external_type,
                                       external_id=str(external_id)))
