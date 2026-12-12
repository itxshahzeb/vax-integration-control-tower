from odoo import fields, models

from ..services.registry import get_service_class


class IctConnector(models.Model):
    """Connector catalog. Rows are created by the connector addons' data files."""
    _name = 'ict.connector'
    _description = "Integration connector"
    _order = 'sequence, name'

    name = fields.Char(required=True, translate=True)
    technical_key = fields.Char(required=True, index=True)
    version = fields.Char()
    supported_features = fields.Text(help="One feature per line, shown in the catalog.")
    installed_module = fields.Char(help="Technical name of the addon that provides this connector.")
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    image_128 = fields.Image(max_width=128, max_height=128)
    integration_count = fields.Integer(compute='_compute_integration_count')
    service_available = fields.Boolean(compute='_compute_service_available',
                                       help="False when the connector's Python code is not loaded.")

    _sql_constraints = [
        ('technical_key_unique', 'UNIQUE(technical_key)', "Each connector key must be unique."),
    ]

    def _compute_integration_count(self):
        groups = self.env['ict.integration']._read_group(
            [('connector_id', 'in', self.ids)], ['connector_id'], ['connector_id'], lazy=False)
        counts = {g['connector_id'][0]: g['__count'] for g in groups}
        for connector in self:
            connector.integration_count = counts.get(connector.id, 0)

    def _compute_service_available(self):
        for connector in self:
            connector.service_available = bool(get_service_class(connector.technical_key))
