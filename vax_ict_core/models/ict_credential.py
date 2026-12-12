from odoo import fields, models

from ..services import crypto


class IctCredential(models.Model):
    """One encrypted secret of an integration.

    The ciphertext column is restricted to the system group and never shown in a
    view; the integration reads it through ``_get_credential`` (sudo). The key
    lives outside the database (see services/crypto.py).
    """
    _name = 'ict.credential'
    _description = "Integration credential"
    _order = 'integration_id, key'

    integration_id = fields.Many2one('ict.integration', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    key = fields.Char(required=True)
    label = fields.Char()
    ciphertext = fields.Text(groups='base.group_system', copy=False)
    is_set = fields.Boolean(readonly=True)
    fingerprint = fields.Char(readonly=True, help="First characters of the SHA-256 of the secret; "
                                                  "tells two values apart without revealing them.")
    set_at = fields.Datetime(readonly=True)
    set_by_id = fields.Many2one('res.users', readonly=True)

    _sql_constraints = [
        ('key_unique', 'UNIQUE(integration_id, key)',
         "A credential key is set once per integration."),
    ]

    def _store(self, value):
        self.ensure_one()
        self.sudo().write({
            'ciphertext': crypto.encrypt(value),
            'is_set': True,
            'fingerprint': crypto.fingerprint(value),
            'set_at': fields.Datetime.now(),
            'set_by_id': self.env.uid,
        })

    def _reveal(self):
        self.ensure_one()
        cipher = self.sudo().ciphertext
        return crypto.decrypt(cipher) if cipher else ''
