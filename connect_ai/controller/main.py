# -*- coding: utf-8 -*
import logging

from werkzeug.exceptions import NotFound

from odoo.http import Controller, route, request

logger = logging.getLogger(__name__)


class ConnectAIController(Controller):

    @route('/connect/query_result/', methods=['POST'], type='jsonrpc', auth='public', csrf=False)
    def query_result(self, **kw):
        rec = request.env['connect.query'].sudo().search([
            ('id', '=', kw.get('rec_id')),
            ('token', '=', kw.get('token'))
        ])
        if not rec:
            raise NotFound()
        rec.update({
            'result': kw.get('result'),
            'error': kw.get('error'),
            'price': kw.get('price'),
            'token': ''
        })
