"""Error taxonomy shared by every connector.

Connector code raises :class:`IctError` (or lets ``requests`` exceptions
through); the worker turns any exception into a category with
:func:`classify_exception` and decides whether to retry.
"""
import requests

from odoo.exceptions import UserError

AUTHENTICATION = 'authentication'
AUTHORIZATION = 'authorization'
RATE_LIMIT = 'rate_limit'
NETWORK = 'network'
PROVIDER_SERVER = 'provider_server'
VALIDATION = 'validation'
BUSINESS_CONFLICT = 'business_conflict'
UNKNOWN = 'unknown'

ERROR_CATEGORIES = [
    (AUTHENTICATION, "Authentication"),
    (AUTHORIZATION, "Authorization"),
    (RATE_LIMIT, "Rate limit"),
    (NETWORK, "Network transient"),
    (PROVIDER_SERVER, "Provider server"),
    (VALIDATION, "Validation"),
    (BUSINESS_CONFLICT, "Business conflict"),
    (UNKNOWN, "Unknown"),
]

# Retried automatically. Unknown errors are retried too, but capped (see UNKNOWN_MAX_ATTEMPTS).
RETRYABLE = {RATE_LIMIT, NETWORK, PROVIDER_SERVER, UNKNOWN}
UNKNOWN_MAX_ATTEMPTS = 2
# Failures that point at the integration itself rather than one record.
ALERT_ADMIN = {AUTHENTICATION, AUTHORIZATION}


class IctError(UserError):
    """A classified connector failure. ``message`` must be safe to show and store.

    It is a UserError so that, when one reaches a button, the user sees the
    message itself instead of a technical error dialog."""

    def __init__(self, message, category=UNKNOWN, http_status=None, retry_after=None, code=None):
        super().__init__(message)
        self.message = message
        self.category = category
        self.http_status = http_status
        self.retry_after = retry_after
        self.code = code

    @property
    def retryable(self):
        return self.category in RETRYABLE


def category_from_status(status):
    if status == 401:
        return AUTHENTICATION
    if status == 403:
        return AUTHORIZATION
    if status == 429:
        return RATE_LIMIT
    if status and status >= 500:
        return PROVIDER_SERVER
    if status and 400 <= status < 500:
        return VALIDATION
    return UNKNOWN


def classify_exception(exc):
    """Return an :class:`IctError` for any exception, without leaking its details."""
    if isinstance(exc, IctError):
        return exc
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return IctError("The provider could not be reached (%s)." % type(exc).__name__, NETWORK)
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        return IctError("The provider answered HTTP %s." % status, category_from_status(status), http_status=status)
    return IctError("Unexpected error (%s). See the server log for the trace." % type(exc).__name__, UNKNOWN)
