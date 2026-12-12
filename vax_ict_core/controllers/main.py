import logging

from odoo import http
from odoo.http import request

from ..services.errors import IctError

_logger = logging.getLogger(__name__)

HARD_LIMIT = 10 * 1024 * 1024


class IctWebhookController(http.Controller):

    @http.route('/ict/webhook/<string:token>', type='http', auth='public', methods=['POST'], csrf=False,
                save_session=False)
    def webhook(self, token, **kwargs):
        """Size check → signature check → persist envelope → acknowledge.

        Business processing happens later in the job worker, so the provider
        gets its 200 quickly and a crash after this point loses nothing.
        """
        env = request.env(su=True)
        integration = env['ict.integration'].search([('webhook_token', '=', token)], limit=1) if token else None
        if not integration or not integration.active or integration.state not in ('active', 'paused', 'error'):
            return request.make_json_response({'error': 'unknown endpoint'}, status=404)

        limit = min(integration.webhook_max_bytes or HARD_LIMIT, HARD_LIMIT)
        length = request.httprequest.content_length
        if length is not None and length > limit:
            env['ict.event']._rejected(integration, 'payload too large')
            return request.make_json_response({'error': 'payload too large'}, status=413)
        raw = request.httprequest.get_data(cache=False)
        if len(raw) > limit:
            env['ict.event']._rejected(integration, 'payload too large')
            return request.make_json_response({'error': 'payload too large'}, status=413)

        headers = {k.lower(): v for k, v in request.httprequest.headers.items()}
        try:
            service = integration._get_service()
            service.verify_webhook(headers, raw)
        except IctError as err:
            env['ict.event']._rejected(integration, err.message)
            return request.make_json_response({'error': 'invalid signature'}, status=401)

        try:
            envelope = service.parse_webhook(headers, raw)
        except IctError as err:
            env['ict.event']._rejected(integration, err.message)
            return request.make_json_response({'error': 'invalid payload'}, status=400)

        event, created = env['ict.event']._ingest(integration, envelope, raw_body=raw, signature_valid=True)
        return request.make_json_response({'received': True, 'duplicate': not created})
