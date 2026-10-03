# -*- coding: utf-8 -*-

import ipaddress
import re
from xml.etree import ElementTree

from odoo import http
from odoo.http import Response, request
from werkzeug.exceptions import NotFound

from ..models.slide import IMAGE_MIMETYPES, MAX_IMAGE_BYTES

ALLOWLIST_PARAM = 'connect_grandstream.screensaver_allow_ips'
_TOKEN_SPLIT = re.compile(r'[\s,;]+')


def _allowlisted_addresses():
    """Parse the source allowlist. Empty, blank, and unusable values allow nothing."""
    raw = request.env['ir.config_parameter'].sudo().get_param(ALLOWLIST_PARAM) or ''
    allowed = set()
    for token in _TOKEN_SPLIT.split(raw.strip()):
        if not token:
            continue
        try:
            allowed.add(ipaddress.ip_address(token))
        except ValueError:
            continue
    return allowed


def _require_allowlisted_source():
    """Reject before any slide lookup. The body matches every other bare 404."""
    allowed = _allowlisted_addresses()
    source = getattr(request.httprequest, 'remote_addr', None) or ''
    try:
        listed = bool(allowed) and ipaddress.ip_address(source) in allowed
    except ValueError:
        listed = False
    if not listed:
        raise NotFound()


def _requested_origin():
    """Scheme plus the Host header the phone sent. Never web.base.url."""
    headers = getattr(request.httprequest, 'headers', None)
    host = headers.get('Host') if headers is not None else None
    if not host:
        raise NotFound()
    scheme = getattr(request.httprequest, 'scheme', None) or 'http'
    return scheme, host


class GrandstreamScreensaver(http.Controller):
    # Public because the handset is anonymous and stores one URL.
    # The allowlist is the only gate.

    @http.route(
        '/connect/grandstream/screensaver/<int:endpoint_id>.xml',
        type='http', auth='public', csrf=False, methods=['GET'],
    )
    def screensaver(self, endpoint_id, **kwargs):
        _require_allowlisted_source()
        endpoint = request.env['connect.endpoint'].sudo().browse(endpoint_id).exists()
        if not endpoint or endpoint.vendor != 'grandstream':
            raise NotFound()
        slides = request.env['connect.grandstream.slide'].sudo().search([
            ('endpoint_id', '=', endpoint.id),
        ])
        scheme, host = _requested_origin()
        root = ElementTree.Element('screensaver')
        for slide in slides:
            ElementTree.SubElement(root, 'image', {
                'path': '%s://%s/connect/grandstream/slide/%s' % (
                    scheme, host, slide.id,
                ),
            })
        payload = ElementTree.tostring(root, encoding='UTF-8', xml_declaration=True)
        return Response(
            payload,
            status=200,
            mimetype='application/xml',
            headers=[('Cache-Control', 'private, no-store')],
        )

    @http.route(
        '/connect/grandstream/slide/<int:slide_id>',
        type='http', auth='public', csrf=False, methods=['GET'],
    )
    def slide(self, slide_id, **kwargs):
        _require_allowlisted_source()
        slide = request.env['connect.grandstream.slide'].sudo().browse(slide_id).exists()
        if not slide or slide.endpoint_id.vendor != 'grandstream':
            raise NotFound()
        attachment = slide.attachment_id.with_context(bin_size=False)
        if attachment.mimetype not in IMAGE_MIMETYPES:
            raise NotFound()
        if (attachment.file_size or 0) > MAX_IMAGE_BYTES:
            raise NotFound()
        data = attachment.raw
        if (
            not isinstance(data, (bytes, bytearray))
            or not data
            or len(data) > MAX_IMAGE_BYTES
        ):
            raise NotFound()
        return Response(
            bytes(data),
            status=200,
            mimetype=attachment.mimetype,
            headers=[
                ('Content-Length', str(len(data))),
                ('Cache-Control', 'private, no-store'),
            ],
        )
