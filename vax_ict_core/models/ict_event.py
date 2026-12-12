import json
import logging
from datetime import timedelta

from psycopg2 import IntegrityError

from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import mute_logger
from odoo.tools.sql import create_index

from ..services import sanitize

_logger = logging.getLogger(__name__)

EVENT_STATES = [
    ('queued', "Queued"),
    ('processed', "Processed"),
    ('ignored', "Ignored"),
    ('failed', "Failed"),
    ('dead', "Dead-letter"),
]
SOURCES = [('webhook', "Webhook"), ('backfill', "Backfill"), ('manual', "Manual")]


class IctEvent(models.Model):
    """Envelope of one provider event, stored before the webhook is acknowledged."""
    _name = 'ict.event'
    _description = "Integration event"
    _order = 'received_at desc, id desc'
    _rec_name = 'provider_event_id'
    _check_company_auto = True

    integration_id = fields.Many2one('ict.integration', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='integration_id.company_id', store=True, index=True)
    connector_key = fields.Char(related='integration_id.connector_key', store=True)
    provider_event_id = fields.Char("Provider event ID", required=True, index=True)
    event_type = fields.Char(index=True)
    external_id = fields.Char("External ID", index=True)
    external_reference = fields.Char()
    source = fields.Selection(SOURCES, default='webhook', required=True)
    received_at = fields.Datetime(default=fields.Datetime.now, required=True, index=True)
    signature_valid = fields.Boolean()
    payload_hash = fields.Char("Payload SHA-256")
    payload_size = fields.Integer("Size (bytes)")
    sanitized_payload = fields.Text(help="Redacted copy of the payload, safe to display.")
    raw_payload = fields.Text(groups='vax_ict_core.group_ict_admin', copy=False,
                              help="Kept only until processed, unless the integration keeps raw payloads.")
    state = fields.Selection(EVENT_STATES, default='queued', required=True, index=True)
    transaction_id = fields.Many2one('ict.transaction', index=True, ondelete='set null')
    duplicate_count = fields.Integer("Duplicate deliveries", readonly=True, default=0)
    last_duplicate_at = fields.Datetime(readonly=True)
    processed_at = fields.Datetime(readonly=True)

    _sql_constraints = [
        ('provider_event_unique', 'UNIQUE(integration_id, provider_event_id)',
         "This provider event was already received."),
    ]

    def init(self):
        create_index(self.env.cr, 'ict_event_state_received_idx', self._table, ['state', 'received_at'])

    @api.model
    def _ingest(self, integration, envelope, raw_body=None, signature_valid=False, source='webhook'):
        """Persist an event envelope and queue its processing.

        Returns ``(event, created)``. A repeated provider event ID is recorded as a
        duplicate delivery on the existing event and nothing is queued.
        """
        self = self.sudo()
        service = integration._get_service()
        payload = envelope.get('payload') or {}
        if raw_body is None:
            raw_body = json.dumps(payload, default=str)
        raw_text = raw_body.decode('utf-8', 'replace') if isinstance(raw_body, bytes) else raw_body
        extra = tuple(k.strip().lower() for k in (integration.redact_keys or '').split(',') if k.strip())
        event_type = envelope.get('event_type') or ''
        handled = service.handled_event_types is None or event_type in service.handled_event_types
        vals = {
            'integration_id': integration.id,
            'provider_event_id': str(envelope['provider_event_id']),
            'event_type': event_type,
            'external_id': envelope.get('external_id') and str(envelope['external_id']),
            'external_reference': envelope.get('external_reference'),
            'source': source,
            'signature_valid': signature_valid,
            'payload_hash': sanitize.payload_hash(raw_body),
            'payload_size': len(raw_text.encode()),
            'sanitized_payload': sanitize.dumps(sanitize.sanitize(payload, service.sensitive_keys + extra)),
            'raw_payload': raw_text if handled else False,
            'state': 'queued' if handled else 'ignored',
        }
        domain = [('integration_id', '=', integration.id), ('provider_event_id', '=', vals['provider_event_id'])]
        event, created = self.search(domain, limit=1), False
        if not event:
            try:
                with mute_logger('odoo.sql_db'), self.env.cr.savepoint():
                    event, created = self.create(vals), True
            except IntegrityError:  # concurrent delivery of the same event
                event = self.search(domain, limit=1)
        if not created:
            self.env.cr.execute(
                "UPDATE ict_event SET duplicate_count = COALESCE(duplicate_count, 0) + 1, last_duplicate_at = now() at time zone 'UTC' "
                "WHERE id = %s", [event.id])
            event.invalidate_recordset(['duplicate_count', 'last_duplicate_at'])
            return event, False

        if source == 'webhook':
            now = fields.Datetime.now()
            if signature_valid and (not integration.webhook_verified or not integration.last_webhook_at
                                    or integration.last_webhook_at < now - timedelta(seconds=60)):
                integration.sudo().with_context(ict_no_audit=True).write(
                    {'last_webhook_at': now, 'webhook_verified': True})
        if handled:
            event._queue_processing()
        return event, True

    def _queue_processing(self):
        Tx = self.env['ict.transaction'].sudo()
        for event in self:
            tx = Tx._get_or_create(
                event.integration_id,
                idempotency_key='%s:%s' % (event.event_type or 'event', event.provider_event_id),
                vals={
                    'external_id': event.external_id,
                    'external_reference': event.external_reference,
                    'event_type': event.event_type,
                    'direction': 'inbound',
                })
            event.transaction_id = tx
            tx._enqueue(kind='process', reason=_("Received %s", event.event_type or _("event")))

    def _payload_for_processing(self):
        """Raw payload as a dict, or None when it is no longer stored."""
        self.ensure_one()
        raw = self.sudo().raw_payload
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def _mark_processed(self, state):
        for event in self.sudo():
            vals = {'state': state}
            if state == 'processed':
                vals['processed_at'] = fields.Datetime.now()
                if not event.integration_id.store_raw_payload:
                    vals['raw_payload'] = False
            event.write(vals)

    def action_view_payload(self):
        self.ensure_one()
        if not self.env.user.has_group('vax_ict_core.group_ict_viewer'):
            raise AccessError(_("You cannot view payloads."))
        return {
            'type': 'ir.actions.act_window', 'res_model': 'ict.event', 'res_id': self.id,
            'view_mode': 'form', 'target': 'current',
        }

    @api.model
    def _rejected(self, integration, reason):
        """Count a rejected delivery without storing anything from it."""
        self.env.cr.execute(
            "UPDATE ict_integration SET webhook_rejected_count = COALESCE(webhook_rejected_count, 0) + 1, "
            "last_rejected_at = now() at time zone 'UTC' WHERE id = %s", [integration.id])
        _logger.warning("ICT webhook rejected for integration %s: %s", integration.id, reason)
