"""Payload redaction. Everything stored for display goes through :func:`sanitize`."""
import hashlib
import json
import re

REDACTED = '[redacted]'
MAX_STRING = 200
MAX_ITEMS = 25
MAX_DEPTH = 6

# Key names (lower-case, substring match) that are always redacted.
SENSITIVE_PATTERNS = (
    'password', 'secret', 'token', 'authorization', 'api_key', 'apikey', 'signature',
    'card', 'cvc', 'cvv', 'iban', 'account_number', 'routing', 'ssn', 'tax_id',
    'email', 'phone', 'address', 'first_name', 'last_name', 'name_on', 'billing_details',
    'shipping_address', 'customer_locale', 'browser_ip', 'client_details', 'fingerprint',
    'birth', 'dob',
)
SAFE_KEYS = {'id', 'object', 'type', 'name', 'status', 'currency', 'amount', 'created', 'updated_at', 'created_at'}

EMAIL_RE = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')
CARD_RE = re.compile(r'\b(?:\d[ -]?){13,19}\b')


def is_sensitive_key(key, extra=()):
    k = str(key).lower()
    if k in SAFE_KEYS:
        return False
    return any(p in k for p in SENSITIVE_PATTERNS) or any(p and p in k for p in extra)


def _scrub_string(value):
    value = EMAIL_RE.sub(REDACTED, value)
    value = CARD_RE.sub(REDACTED, value)
    if len(value) > MAX_STRING:
        value = value[:MAX_STRING] + '…'
    return value


def sanitize(payload, extra_keys=(), depth=0):
    """Return a redacted, size-bounded copy of a JSON-like structure."""
    if depth > MAX_DEPTH:
        return '…'
    if isinstance(payload, dict):
        out = {}
        for key, value in list(payload.items())[:MAX_ITEMS * 2]:
            out[key] = REDACTED if is_sensitive_key(key, extra_keys) and value not in (None, '', [], {}) \
                else sanitize(value, extra_keys, depth + 1)
        return out
    if isinstance(payload, list):
        items = [sanitize(v, extra_keys, depth + 1) for v in payload[:MAX_ITEMS]]
        if len(payload) > MAX_ITEMS:
            items.append('… %s more' % (len(payload) - MAX_ITEMS))
        return items
    if isinstance(payload, str):
        return _scrub_string(payload)
    return payload


def payload_hash(raw):
    if isinstance(raw, str):
        raw = raw.encode()
    return hashlib.sha256(raw or b'').hexdigest()


def dumps(payload):
    return json.dumps(payload, indent=2, sort_keys=True, default=str)


def safe_message(message, limit=500):
    """Strip anything that looks like a secret or personal data from an error message."""
    message = _scrub_string(str(message or ''))
    message = re.sub(r'(?i)(bearer|basic)\s+\S+', r'\1 ' + REDACTED, message)
    message = re.sub(r'\b(sk|rk|pk|whsec|shpat|shpss|shpca)_[A-Za-z0-9_]+', REDACTED, message)
    return message[:limit]
