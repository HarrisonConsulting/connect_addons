from odoo import http
from odoo.http import request
from ..tools.policy import FETCH_KEYS, xml


class Callback(http.Controller):
    @http.route('/connect_apidaze/xml/<int:config_id>/<string:bearer>',
                type='http', auth='public', methods=['GET'],
                save_session=False)
    def script(self, config_id, bearer, **params):
        body = xml()
        # Bound input before database/provider work. Duplicate query/form keys
        # are rejected rather than choosing an attacker-controlled first/last.
        values = (request.httprequest.args
                  if (request.httprequest.content_length or 0) == 0
                  and len(request.httprequest.query_string) <= 8192 else {})
        if (values and len(values) <= FETCH_KEYS
                and all(len(values.getlist(k)) == 1 and len(k) <= 64
                        and len(v) <= 512 for k, v in values.items())):
            try:
                body = request.env['connect.apidaze.intent']._callback(config_id, bearer, dict(values))
            except Exception:
                # No traceback or request address is logged. A fault serves the called number's stored
                # route, so a caller is not hung up on; anything else, or a second fault, is terminal XML.
                try:
                    body = request.env['connect.apidaze.number']._stored_script(config_id, bearer, dict(values))
                except Exception:
                    body = xml()
        return request.make_response(body, headers=[
            ('Content-Type', 'text/xml; charset=utf-8'), ('Cache-Control', 'no-store')])

    @http.route('/connect_apidaze/recording/<int:recording_id>', type='http', auth='user', methods=['GET'])
    def recording(self, recording_id, **params):
        """Stream one recording after an access check. The browser is never sent elsewhere."""
        row = request.env['connect.apidaze.recording'].sudo().browse(recording_id).exists()
        status, body, headers = (row._browser_response(request.env.user) if row else (
            404, b'', request.env['connect.apidaze.recording']._absent_headers()))
        return request.make_response(body, headers=headers, status=status)
