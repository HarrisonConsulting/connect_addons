import re
from urllib.parse import urlparse

from twilio.base.exceptions import TwilioRestException

from odoo import _, api, fields, models
from odoo.exceptions import UserError

MEDIA_PATH_RE = re.compile(r'/Messages/(\w+)/Media/(ME\w+)')


class MessageMedia(models.Model):
    _inherit = 'connect.message.media'

    media_sid = fields.Char(
        string='Media SID', readonly=True, copy=False,
        help='Twilio identifier of this media, used to delete it at Twilio.',
    )

    def _twilio_media_path(self):
        """(message SID, media SID) of the media URL, or False when it has no such path."""
        self.ensure_one()
        match = MEDIA_PATH_RE.search(urlparse(self.media_url or '').path)
        return match.groups() if match else False

    def _twilio_media_sids(self):
        """(message SID, media SID) to delete, proven by the row, its message and its URL.

        Raises unless the message and the media SID are both known and every
        source that names one agrees, so a delete can never be sent for, or
        recorded against, a media that is not this one.
        """
        self.ensure_one()
        path = self._twilio_media_path()
        message_sid = self.message_id.message_sid
        if not path or not message_sid:
            raise UserError(_('The Twilio message and media SIDs are not both known.'))
        url_message_sid, url_media_sid = path
        if url_message_sid != message_sid or (
                self.media_sid and self.media_sid != url_media_sid):
            raise UserError(_('The Twilio SIDs of this media do not match its message.'))
        return message_sid, url_media_sid

    @api.model
    def _receive_media_values(self, params):
        values = super()._receive_media_values(params)
        for item in values:
            match = MEDIA_PATH_RE.search(urlparse(item['media_url']).path)
            if match:
                item['media_sid'] = match.group(2)
        return values

    def _twilio_owns_copy(self):
        """True when Twilio holds this media: its URL is on a Twilio host."""
        self.ensure_one()
        host = (urlparse(self.media_url or '').hostname or '').lower()
        return host == 'twilio.com' or host.endswith('.twilio.com')

    def _provider_owns_copy(self):
        self.ensure_one()
        return self._twilio_owns_copy() or super()._provider_owns_copy()

    def _provider_delete_copy(self):
        """DELETE Messages/{sid}/Media/{sid} at Twilio. A 404 means it is already gone."""
        self.ensure_one()
        if not self._twilio_owns_copy():
            return super()._provider_delete_copy()
        message_sid, media_sid = self._twilio_media_sids()
        client = self.env['connect.settings'].sudo().get_client()
        try:
            deleted = client.messages(message_sid).media(media_sid).delete()
        except TwilioRestException as error:
            if error.status == 404:
                return True
            raise
        return deleted is True
