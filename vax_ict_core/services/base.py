"""Base class for connector services.

Network calls live here and in subclasses only, never in ORM CRUD methods.
"""
import logging
import time

import requests

from .errors import IctError, NETWORK, VALIDATION, category_from_status
from .sanitize import safe_message

_logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30


class ConnectorService:
    technical_key = None
    #: [(key, label, help)] secrets this connector needs
    credential_keys = []
    #: extra payload keys to redact on top of the default list
    sensitive_keys = ()
    #: event types the connector processes; None = all
    handled_event_types = None

    def __init__(self, integration):
        integration.ensure_one()
        self.integration = integration
        self.env = integration.env
        self.last_http_status = None
        self.last_latency_ms = None

    # ------------------------------------------------------------------
    # Credentials and HTTP
    # ------------------------------------------------------------------
    def credential(self, key, required=True):
        value = self.integration._get_credential(key)
        if required and not value:
            raise IctError("The credential '%s' is not set on integration %s." % (key, self.integration.name),
                           VALIDATION)
        return value

    def request(self, method, url, *, headers=None, params=None, json=None, data=None, auth=None):
        """HTTP call with timeouts and error classification. Never logs headers or bodies."""
        started = time.monotonic()
        try:
            response = requests.request(
                method, url, headers=headers, params=params, json=json, data=data, auth=auth,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise IctError("The provider could not be reached (%s)." % type(exc).__name__, NETWORK) from exc
        finally:
            self.last_latency_ms = int((time.monotonic() - started) * 1000)
        self.last_http_status = response.status_code
        _logger.info("ICT %s %s %s -> %s in %sms", self.technical_key, method, url.split('?')[0],
                     response.status_code, self.last_latency_ms)
        if response.status_code >= 400:
            retry_after = response.headers.get('Retry-After')
            try:
                retry_after = float(retry_after) if retry_after else None
            except ValueError:
                retry_after = None
            raise IctError(
                "%s answered HTTP %s: %s" % (self.technical_key, response.status_code,
                                             safe_message(self._error_detail(response), 200)),
                category_from_status(response.status_code),
                http_status=response.status_code, retry_after=retry_after)
        return response

    def _error_detail(self, response):
        try:
            body = response.json()
        except ValueError:
            return response.reason or ''
        error = body.get('error') or body.get('errors') or body
        if isinstance(error, dict):
            return error.get('message') or error.get('code') or str(error)[:200]
        return str(error)[:200]

    # ------------------------------------------------------------------
    # Contract implemented by connectors
    # ------------------------------------------------------------------
    def test_connection(self):
        """Check credentials with a harmless call. Return a short, safe message."""
        raise NotImplementedError

    def health_check(self):
        return self.test_connection()

    def webhook_setup_info(self):
        """Text shown on the Webhooks tab."""
        return ''

    def verify_webhook(self, headers, raw_body):
        """Raise IctError(AUTHENTICATION) when the signature is missing or wrong."""
        raise NotImplementedError

    def parse_webhook(self, headers, raw_body):
        """Return a dict: provider_event_id, event_type, external_id, external_reference, payload."""
        raise NotImplementedError

    def fetch_payload(self, transaction):
        """Fetch the authoritative object again (used when no payload is kept)."""
        raise IctError("This connector cannot fetch the record again; the payload is no longer stored.",
                       VALIDATION)

    def process(self, transaction, payload, replay=False):
        """Apply the business operation idempotently.

        Return a dict with optional keys ``odoo_model``, ``odoo_res_id``, ``message``.
        """
        raise NotImplementedError

    def backfill(self, date_from, date_to=None):
        """Return envelopes (as parse_webhook) for records changed in the window."""
        return []

    def reconciliation_fields(self):
        """Fields compared between provider and Odoo, besides amount, currency and status."""
        return []

    def fetch_external_records(self, date_from, date_to):
        """Return normalized provider records: dicts with key, reference, amount, currency, status, date, values."""
        raise NotImplementedError

    def fetch_odoo_records(self, date_from, date_to):
        """Return normalized Odoo records: same keys plus odoo_model, odoo_res_id."""
        raise NotImplementedError
