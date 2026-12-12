from cryptography.fernet import Fernet

from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import config

from odoo.addons.vax_ict_core.services import backoff, crypto, errors, sanitize


@tagged('post_install', '-at_install', 'vax_ict')
class TestServices(TransactionCase):

    def _with_keys(self, primary, old=None):
        saved = {k: config._runtime_options.get(k) for k in (crypto.KEY_OPTION, crypto.OLD_KEYS_OPTION)}
        config._runtime_options[crypto.KEY_OPTION] = primary
        config._runtime_options[crypto.OLD_KEYS_OPTION] = old or ''

        def restore():
            for k, v in saved.items():
                if v is None:
                    config._runtime_options.pop(k, None)
                else:
                    config._runtime_options[k] = v
        self.addCleanup(restore)

    def test_encrypt_roundtrip_and_rotation(self):
        old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        self._with_keys(old_key)
        token = crypto.encrypt('shpat_secret')
        self.assertNotIn('shpat_secret', token)
        self.assertEqual(crypto.decrypt(token), 'shpat_secret')
        # rotate: new primary, old kept for decryption
        self._with_keys(new_key, old_key)
        self.assertEqual(crypto.decrypt(token), 'shpat_secret')
        rotated = crypto.rotate(token)
        self._with_keys(new_key)
        self.assertEqual(crypto.decrypt(rotated), 'shpat_secret')
        with self.assertRaises(errors.IctError):
            crypto.decrypt(token)  # old ciphertext without the old key

    def test_missing_key(self):
        self._with_keys('')
        saved_file = config._file_options.pop(crypto.KEY_OPTION, None)
        if saved_file:
            self.addCleanup(config._file_options.__setitem__, crypto.KEY_OPTION, saved_file)
        self.assertFalse(crypto.is_configured())
        with self.assertRaises(errors.IctError):
            crypto.encrypt('x')

    def test_sanitize(self):
        payload = {
            'id': 'evt_1', 'email': 'a@b.com', 'note': 'call me at a@b.com',
            'customer': {'first_name': 'Ann', 'phone': '+1 555'},
            'card': {'number': '4242424242424242'}, 'api_key': 'sk_live_x',
            'items': list(range(40)), 'amount': 100, 'long': 'x' * 500,
        }
        clean = sanitize.sanitize(payload, extra_keys=('customer',))
        self.assertEqual(clean['id'], 'evt_1')
        self.assertEqual(clean['email'], sanitize.REDACTED)
        self.assertEqual(clean['customer'], sanitize.REDACTED)
        self.assertEqual(clean['card'], sanitize.REDACTED)
        self.assertEqual(clean['api_key'], sanitize.REDACTED)
        self.assertNotIn('a@b.com', clean['note'])
        self.assertEqual(clean['amount'], 100)
        self.assertEqual(len(clean['items']), sanitize.MAX_ITEMS + 1)
        self.assertLessEqual(len(clean['long']), sanitize.MAX_STRING + 1)
        self.assertNotIn('4242424242424242', sanitize.sanitize({'text': 'card 4242 4242 4242 4242'})['text'])

    def test_safe_message(self):
        msg = sanitize.safe_message('Bearer abc.def failed for sk_test_123 and x@y.org')
        self.assertNotIn('abc.def', msg)
        self.assertNotIn('sk_test_123', msg)
        self.assertNotIn('x@y.org', msg)

    def test_backoff_bounded_with_jitter(self):
        self.assertEqual(backoff.next_delay(1, 30, 3600, rng=lambda: 1.0), 30)
        self.assertEqual(backoff.next_delay(1, 30, 3600, rng=lambda: 0.0), 15)
        self.assertEqual(backoff.next_delay(3, 30, 3600, rng=lambda: 1.0), 120)
        self.assertEqual(backoff.next_delay(20, 30, 3600, rng=lambda: 1.0), 3600)
        self.assertEqual(backoff.next_delay(1, 30, 3600, retry_after=90, rng=lambda: 0.0), 90)
        for n in range(1, 30):
            self.assertLessEqual(backoff.next_delay(n, 30, 600), 600)

    def test_error_classification(self):
        import requests
        self.assertEqual(errors.classify_exception(requests.Timeout()).category, errors.NETWORK)
        response = requests.Response()
        response.status_code = 429
        self.assertEqual(errors.classify_exception(requests.HTTPError(response=response)).category, errors.RATE_LIMIT)
        self.assertEqual(errors.category_from_status(401), errors.AUTHENTICATION)
        self.assertEqual(errors.category_from_status(403), errors.AUTHORIZATION)
        self.assertEqual(errors.category_from_status(502), errors.PROVIDER_SERVER)
        self.assertEqual(errors.category_from_status(422), errors.VALIDATION)
        err = errors.classify_exception(KeyError('secret-value'))
        self.assertEqual(err.category, errors.UNKNOWN)
        self.assertNotIn('secret-value', err.message)
