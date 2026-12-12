"""Credential encryption.

The key never lives in the database. It is read from the Odoo server
configuration file (or the environment)::

    [options]
    ict_encryption_key = <Fernet key>
    ict_encryption_old_keys = <old key>,<older key>   ; optional, for rotation

Generate a key with::

    python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

To rotate: put the new key in ``ict_encryption_key``, move the previous one to
``ict_encryption_old_keys``, restart, then run *Re-encrypt credentials* from
the settings. Afterwards the old key can be removed.
"""
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from odoo.tools import config

from .errors import IctError, VALIDATION

KEY_OPTION = 'ict_encryption_key'
OLD_KEYS_OPTION = 'ict_encryption_old_keys'
ENV_KEY = 'ODOO_ICT_ENCRYPTION_KEY'


def _configured_keys():
    primary = config.get(KEY_OPTION) or os.environ.get(ENV_KEY) or ''
    old = config.get(OLD_KEYS_OPTION) or ''
    keys = [primary.strip()] + [k.strip() for k in old.split(',')]
    return [k for k in keys if k]


def is_configured():
    return bool(_configured_keys()) and bool(config.get(KEY_OPTION) or os.environ.get(ENV_KEY))


def _fernet():
    keys = _configured_keys()
    if not is_configured():
        raise IctError(
            "No encryption key is configured. Add 'ict_encryption_key' to the Odoo "
            "configuration file and restart the server.", VALIDATION)
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except ValueError as exc:
        raise IctError("The configured encryption key is not a valid Fernet key.", VALIDATION) from exc


def encrypt(value):
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token):
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise IctError(
            "A stored credential cannot be decrypted with the configured key. "
            "Restore the previous key in 'ict_encryption_old_keys' or set the credential again.",
            VALIDATION) from exc


def rotate(token):
    """Re-encrypt with the primary key."""
    return _fernet().rotate(token.encode()).decode()


def fingerprint(value):
    """Short, non-reversible marker to tell two secrets apart in the audit log."""
    return hashlib.sha256(value.encode()).hexdigest()[:8]
