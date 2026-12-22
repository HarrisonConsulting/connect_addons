from odoo import api, fields, models

from ..tools.client import Client, ProviderError


class Recording(models.Model):
    _name = 'connect.apidaze.recording'
    _description = 'A recording held for one company and played only through Connect'
    _order = 'id desc'

    company_id = fields.Many2one(
        'res.company', required=True, index=True, ondelete='restrict',
        help='The company this recording belongs to. Only people allowed on the call can hear it.')
    call_id = fields.Many2one(
        'connect.call', string='Call', index=True, ondelete='set null',
        help='The call this recording belongs to, when the history has that call.')
    intent_id = fields.Many2one(
        'connect.apidaze.intent', string='Placed call', index=True, ondelete='set null',
        help='The placed call this recording was started on.')
    inbound_id = fields.Many2one(
        'connect.apidaze.inbound', string='Incoming call', index=True, ondelete='set null',
        help='The incoming call this message was left on.')
    carrier_ref = fields.Char(
        string='Recording name', readonly=True,
        help='The name the phone service gave this recording. It stays on the server and is never sent to a browser.')
    kind = fields.Selection(
        [('call', 'Call'), ('voicemail', 'Message')], required=True, default='call',
        help='Whether a person started this during a call, or a caller left it as a message.')
    stopped = fields.Boolean(
        default=False, help='Whether a person asked for this recording to stop.')

    def _browser_path(self):
        """The only address a browser is given. It names this row and nothing about the phone service."""
        self.ensure_one()
        return '/connect_apidaze/recording/%d' % self.id

    @api.model
    def _absent_headers(self):
        return [
            ('Content-Type', 'audio/wav'),
            ('Cache-Control', 'no-store'),
            ('X-Content-Type-Options', 'nosniff'),
        ]

    def _may_hear(self, user):
        """Whether USER may hear this recording. A stranger and a missing row are the same answer."""
        self.ensure_one()
        user = user or self.env.user
        if not user or user._is_public():
            return False
        if user._is_system() or (user.has_group('connect.group_admin') and self.company_id in user.company_ids):
            return True
        if self.intent_id and self.intent_id.user_id == user:
            return True
        inbound = self.inbound_id
        if inbound and (inbound.user_id == user or user in inbound.rung_user_ids):
            return True
        call = self.call_id
        if call and (call.caller_user == user or call.answered_user == user or user in call.called_users):
            return True
        return False

    def _audio_bytes(self):
        """The recording bytes, or None. A failure carries no address."""
        self.ensure_one()
        row = self.sudo()
        if not row.carrier_ref:
            return None
        try:
            if row.intent_id and row.intent_id.sid:
                client = row.intent_id._custody_client()
                return client.recording_audio(row.intent_id.sid, row.carrier_ref)
            inbound = row.inbound_id
            if inbound and inbound.sid and inbound.config_id:
                client = Client(*inbound.config_id._credentials())
                return client.recording_audio(inbound.sid, row.carrier_ref)
        except ProviderError:
            return None
        except Exception:
            return None
        return None

    def _stream_for(self, user):
        """Bytes for USER, or None when USER may not hear this or the bytes cannot be read."""
        self.ensure_one()
        if not self._may_hear(user):
            return None
        return self._audio_bytes()

    def _browser_response(self, user):
        """Status, body and headers for USER. There is no Location and no address of the phone service."""
        self.ensure_one()
        headers = self._absent_headers()
        body = self._stream_for(user)
        if not body:
            return 404, b'', headers
        return 200, body, headers
