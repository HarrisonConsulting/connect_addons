# -*- coding: utf-8 -*-
"""Portal voicemail + mailbox controllers.

All routes are gated by the framework's portal access check and scope data
through ``connect.call._portal_base_domain`` (member boxes only) via the
``portal.scope.mixin`` helpers — the controller gate decides *who*, the domain
decides *which rows*. Reads/writes run sudo after scoping, mirroring the
pattern of a dealer portal.

Mailbox config covers the email-to-voicemail toggle. Voicemail greeting
upload and a voicemail PIN do not exist (the latter has no model field).
"""

import base64
import logging

import requests

from odoo import Command, fields, http
from odoo.http import request

from .portal_base import PortalOwlController, portal_route_guard

# Mirrors connect.controllers.main HTTP_API_TIMEOUT for provider media fetches.
_logger = logging.getLogger(__name__)
_MEDIA_TIMEOUT = 30


class ConnectPortalVoicemail(PortalOwlController):
    _portal_access_method = '_can_access_connect_portal'

    # ------------------------------------------------------------------
    # Page
    # ------------------------------------------------------------------
    @http.route('/connect-portal/voicemail', type='http', auth='user', website=True)
    @portal_route_guard
    def voicemail_page(self, **kw):
        return self._render_portal_page('connect_portal.voicemail_page')

    @http.route('/connect-portal/voicemail/<int:call_id>', type='http', auth='user', website=True)
    @portal_route_guard
    def voicemail_detail_page(self, call_id, **kw):
        return self._render_portal_page(
            'connect_portal.voicemail_detail_page', {'call_id': call_id})

    # ------------------------------------------------------------------
    # Data (jsonrpc)
    # ------------------------------------------------------------------
    @http.route('/connect-portal/agent/context', type='jsonrpc', auth='user', website=True)
    @portal_route_guard
    def agent_context(self, **kw):
        cuser = self._own_connect_user()
        return {
            'name': request.env.user.name,
            'mailbox': {
                'box_name': cuser.voicemail_box_id.name if cuser else '',
                'email_enabled': bool(cuser.voicemail_email_enabled) if cuser else False,
            },
        }

    @http.route('/connect-portal/voicemail/list', type='jsonrpc', auth='user', website=True)
    @portal_route_guard
    def voicemail_list(self, offset=0, limit=25, **kw):
        Call = request.env['connect.call']
        domain = [('call_result', '=', 'voicemail')]
        offset = max(0, int(offset or 0))
        limit = min(100, max(1, int(limit or 25)))
        calls = Call._portal_scoped_search(
            domain, order='create_date desc', offset=offset, limit=limit)
        return {
            'voicemails': [self._serialize_voicemail(c) for c in calls],
            'stages': self._stages(),
            'total': Call._portal_scoped_count(domain),
            'offset': offset,
            'limit': limit,
        }

    @http.route('/connect-portal/voicemail/get', type='jsonrpc', auth='user', website=True)
    @portal_route_guard
    def voicemail_get(self, call_id, **kw):
        call = request.env['connect.call']._portal_scoped_get(int(call_id))
        if not call:
            return {'error': 'not_found'}
        return {'voicemail': self._serialize_voicemail(call),
                'stages': self._stages()}

    @http.route('/connect-portal/voicemail/update', type='jsonrpc', auth='user', website=True)
    @portal_route_guard
    def voicemail_update(self, call_id, stage_id=None, assigned=None, **kw):
        call = request.env['connect.call']._portal_scoped_get(int(call_id))
        if not call:
            return {'error': 'not_found'}
        vals = {}
        if stage_id is not None:
            if stage_id:
                stage = request.env['connect.voicemail_stage'].sudo().browse(
                    int(stage_id)).exists()
                if not stage:
                    return {'error': 'bad_stage'}
                vals['voicemail_stage_id'] = stage.id
            else:
                vals['voicemail_stage_id'] = False
        if assigned is not None:
            uid = request.env.user.id
            vals['voicemail_assignee_ids'] = [
                Command.link(uid) if assigned else Command.unlink(uid)]
        if vals:
            call.write(vals)  # call is already sudo from _portal_scoped_get
        return {'ok': True, 'voicemail': self._serialize_voicemail(call)}

    @http.route('/connect-portal/mailbox/config', type='jsonrpc', auth='user', website=True)
    @portal_route_guard
    def mailbox_config(self, email_enabled=None, **kw):
        cuser = self._own_connect_user()
        if not cuser:
            return {'error': 'no_identity'}
        if email_enabled is not None:
            cuser.write({'voicemail_email_enabled': bool(email_enabled)})
        return {'email_enabled': cuser.voicemail_email_enabled,
                'box_name': cuser.voicemail_box_id.name or ''}

    # ------------------------------------------------------------------
    # Media serve — authorized by box membership, not the telephony group
    # ------------------------------------------------------------------
    @http.route('/connect-portal/voicemail/audio/<int:call_id>', type='http', auth='user')
    def voicemail_audio(self, call_id, **kw):
        self._check_portal_access()
        # Fail closed: missing and out-of-scope are indistinguishable (404),
        # so the route is not an id-existence oracle.
        call = request.env['connect.call']._portal_scoped_get(call_id)
        if not call:
            raise request.not_found()
        return self._serve_voicemail_media(call)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _own_connect_user(self):
        return request.env['connect.user'].sudo().search(
            [('user', '=', request.env.user.id)], limit=1)

    def _stages(self):
        stages = request.env['connect.voicemail_stage'].sudo().search(
            [], order='sequence, id')
        return [{'id': s.id, 'name': s.name} for s in stages]

    def _serialize_voicemail(self, call):
        return {
            'id': call.id,
            'caller': call.caller or '',
            'partner_name': call.partner.name or '',
            'duration': call.voicemail_duration or 0,
            'duration_human': call.voicemail_duration_human or '00:00',
            'transcript': call.voicemail_transcript or '',
            'stage_id': call.voicemail_stage_id.id or False,
            'stage_name': call.voicemail_stage_id.name or '',
            'box_name': call.voicemail_box_id.name or '',
            'received': fields.Datetime.to_string(call.create_date) or '',
            'assigned_to_me': request.env.user.id in call.voicemail_assignee_ids.ids,
            'has_audio': bool(call.voicemail_attachment_id or call.voicemail_url),
        }

    def _serve_voicemail_media(self, call):
        """Stream the voicemail bytes. Prefer the local attachment; fall back
        to proxying the provider recording with its own credentials (mirrors
        connect.controllers.main._serve_media)."""
        if call.voicemail_attachment_id:
            att = call.voicemail_attachment_id.sudo()
            data = base64.b64decode(att.datas) if att.datas else b''
            return request.make_response(data, headers=[
                ('Content-Type', att.mimetype or 'audio/wav'),
                ('Content-Disposition', http.content_disposition(
                    att.name or f'voicemail_{call.id}.wav')),
            ])
        recording = call.sudo().voicemail_recording_id
        if recording:
            try:
                data = recording._download_recording_bytes()
            except Exception as error:
                _logger.error('Audio of voicemail %s cannot be read: %s',
                              call.id, type(error).__name__)
                raise request.not_found()
            return request.make_response(data, headers=[
                ('Content-Type', recording._stored_content_type(data)),
                ('Content-Disposition', http.content_disposition(
                    recording.recording_filename or f'voicemail_{call.id}.wav')),
            ])
        # _get_media_auth() hands back credentials only for a host its own
        # provider module recognizes; refusing here rather than proxying
        # with no credentials keeps an operator-set, RPC-writable
        # voicemail_url from turning this route into an open proxy.
        url = call.voicemail_url or ''
        auth = request.env['connect.settings'].sudo()._get_media_auth(url) if url else None
        if not url or auth is None:
            raise request.not_found()
        resp = requests.get(url, auth=auth, timeout=_MEDIA_TIMEOUT)
        if resp.status_code != 200:
            raise request.not_found()
        return request.make_response(resp.content, headers=[
            ('Content-Type', 'audio/wav'),
            ('Content-Disposition', http.content_disposition(
                f'voicemail_{call.id}.wav')),
        ])
