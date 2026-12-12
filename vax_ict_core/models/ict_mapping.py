from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

TRANSFORMS = [
    ('none', "As is"),
    ('strip', "Trim spaces"),
    ('lower', "Lower case"),
    ('upper', "Upper case"),
    ('int', "Integer"),
    ('float', "Decimal"),
    ('bool', "Yes / no"),
]


def _transform(value, key):
    if value is None:
        return None
    if key == 'strip':
        return str(value).strip()
    if key == 'lower':
        return str(value).strip().lower()
    if key == 'upper':
        return str(value).strip().upper()
    if key == 'int':
        return int(float(value))
    if key == 'float':
        return float(value)
    if key == 'bool':
        return str(value).strip().lower() in ('1', 'true', 'yes', 'y', 'on')
    return value


def _dig(payload, path):
    """Read 'a.b.0.c' from nested dicts/lists."""
    current = payload
    for part in path.split('.'):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


class IctMapping(models.Model):
    """Maps a provider payload field onto an Odoo field when a connector writes
    a record. Connectors call ``_apply`` with the target model."""
    _name = 'ict.mapping'
    _description = "Integration field mapping"
    _inherit = ['ict.audited.mixin']
    _order = 'integration_id, sequence, id'
    _ict_audit_action = 'mapping'

    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    sequence = fields.Integer(default=10)
    direction = fields.Selection([('inbound', "Provider → Odoo"), ('outbound', "Odoo → Provider")],
                                 default='inbound', required=True)
    external_field = fields.Char(required=True, help="Path in the payload, e.g. 'note' or 'customer.tags'.")
    odoo_model = fields.Char(required=True, help="Technical model, e.g. sale.order")
    odoo_field = fields.Char(required=True, help="Technical field name, e.g. client_order_ref")
    transform_key = fields.Selection(TRANSFORMS, string="Transformation", default='none', required=True)
    required = fields.Boolean(help="Fail the transaction (validation error) when the value is missing.")
    default_value = fields.Char("Fallback", help="Used when the payload has no value.")
    active = fields.Boolean(default=True)

    @api.constrains('odoo_model', 'odoo_field')
    def _check_target(self):
        for rec in self:
            model = self.env.get(rec.odoo_model)
            if model is None:
                raise ValidationError(_("Model %s does not exist.", rec.odoo_model))
            field = model._fields.get(rec.odoo_field)
            if not field or field.compute and not field.inverse or field.type in ('one2many', 'many2many'):
                raise ValidationError(_("%(model)s has no writable simple field %(field)s.",
                                        model=rec.odoo_model, field=rec.odoo_field))
            if rec.odoo_field in ('company_id', 'state', 'id') or field.groups:
                raise ValidationError(_("Field %s cannot be mapped.", rec.odoo_field))

    @api.model
    def _apply(self, integration, odoo_model, payload, direction='inbound'):
        """Return Odoo vals from ``payload`` for the integration's active mappings.

        Raises ValueError (handled as a validation error) for a missing required value.
        """
        vals = {}
        mappings = self.sudo().search([('integration_id', '=', integration.id), ('odoo_model', '=', odoo_model),
                                       ('direction', '=', direction), ('active', '=', True)])
        for mapping in mappings:
            value = _dig(payload, mapping.external_field)
            if value in (None, '') and mapping.default_value:
                value = mapping.default_value
            if value in (None, ''):
                if mapping.required:
                    raise ValueError(_("Required field %s is missing in the payload.", mapping.external_field))
                continue
            try:
                vals[mapping.odoo_field] = _transform(value, mapping.transform_key)
            except (TypeError, ValueError) as exc:
                raise ValueError(_("Field %(f)s cannot be converted (%(t)s).",
                                   f=mapping.external_field, t=mapping.transform_key)) from exc
        return vals
