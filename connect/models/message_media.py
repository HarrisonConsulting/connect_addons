import base64
import logging
import mimetypes
from urllib.parse import urlparse

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..tools.job import write_result
from .media_fetch import (
    fetch_trusted_media, is_inline_type, normalize_content_type, safe_content_type)

logger = logging.getLogger(__name__)


class MessageMedia(models.Model):
    """One attachment of a message, kept in our archive.

    The carrier URL stays on the row after the carrier copy is deleted, as a
    record of where the media came from. The message widget and the media
    route read the archived copy.
    """
    _name = 'connect.message.media'
    _description = 'Message Media'
    _inherit = ['connect.carrier.copy']
    _order = 'sequence, id'
    _archive_field = 'content'
    _provider_delete_setting = 'delete_provider_media'
    _carrier_cron = 'connect.cron_archive_message_media'

    message_id = fields.Many2one(
        'connect.message', required=True, ondelete='cascade', index=True,
        help='The message this media was sent with.',
    )
    sequence = fields.Integer(help='Position of this media in the message.')
    media_url = fields.Char(
        help='Where the carrier held this media. The URL stays after the carrier copy is deleted.',
    )
    content_type = fields.Char(help='The media type, as the carrier reported it.')
    content = fields.Binary(
        attachment=True, readonly=True,
        help='Our archived copy of the media.',
    )
    filename = fields.Char(help='File name of the archived copy.')

    @api.model_create_multi
    def create(self, vals_list):
        recs = super().create(vals_list)
        recs._queue_provider_delete()
        return recs

    def _queue_provider_delete(self):
        """Mark copies for archiving, then deleting at the carrier when wanted."""
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            return
        settings = self.env['connect.settings'].sudo()
        todo = self.filtered(
            lambda rec: not rec.provider_deleted_at
            and not rec.provider_delete_pending
            and rec.media_url
            and rec._archive_queueable()
            and settings._is_trusted_media_url(rec.media_url))
        if todo:
            todo._enqueue_carrier_copy()

    def _served_type(self):
        """The media type this record is sent as, or '' when it must be a download."""
        self.ensure_one()
        content_type = normalize_content_type(self.content_type)
        return content_type if is_inline_type(content_type) else ''

    def _fetch_carrier_bytes(self):
        """Download the media from the carrier. Returns (bytes, content type)."""
        self.ensure_one()
        return fetch_trusted_media(self.env['connect.settings'].sudo(), self.media_url)

    def _ingest_archive_copy(self):
        """Pull the carrier bytes into the attachment. Returns True when it wrote them."""
        self.ensure_one()
        if self._archive_mode() != 'attachment' or self._archive_available() or not self.media_url:
            return False
        content, content_type = self._fetch_carrier_bytes()
        content_type = safe_content_type(self.content_type or content_type)
        extension = mimetypes.guess_extension(content_type) or ''

        def store():
            if not self.exists() or self._archive_available():
                return False
            self.write({
                'content': base64.b64encode(content),
                'content_type': content_type,
                'filename': self.filename or 'media-{}{}'.format(self.id, extension),
            })
            return True

        return write_result(self.env, store)

    def _read_archive_copy(self):
        """(bytes, content type) of the copy we hold, or None.

        The attachment answers here. A storage module that keeps the copy
        elsewhere overrides this together with _archive_available.
        """
        self.ensure_one()
        if not self.content:
            return None
        return base64.b64decode(self.content), normalize_content_type(self.content_type)

    def _media_bytes(self):
        """Return (bytes, content type) of this media.

        A copy we already hold wins over the carrier, so a switch of archive
        storage after ingest never refetches media the carrier has deleted.
        Otherwise the copy is archived on first use. With recording_storage =
        'twilio' the carrier keeps the media by choice, so it is proxied and
        not stored.
        """
        self.ensure_one()
        copy = self._read_archive_copy()
        if copy:
            return copy
        if self._archive_mode() is None:
            return self._fetch_carrier_bytes()
        self._ingest_archive_copy()
        copy = self._read_archive_copy()
        if not copy:
            raise UserError(_('This media is not available.'))
        return copy

    @api.model
    def _cron_archive_message_media(self, limit=20):
        """Archive queued media, then delete it at the carrier where that is wanted."""
        self._run_carrier_cron(limit)

    @api.model
    def _receive_media_values(self, params):
        """One values dict per trusted media item a carrier webhook announced.

        An item on a host no provider admits is dropped and logged, so the
        archive step never fetches a webhook-chosen address.
        """
        try:
            count = int(params.get('NumMedia') or 0)
        except (TypeError, ValueError):
            return []
        settings = self.env['connect.settings'].sudo()
        values = []
        for index in range(count):
            url = params.get('MediaUrl{}'.format(index))
            if not url:
                continue
            if not settings._is_trusted_media_url(url):
                logger.warning(
                    'Dropped message media %s from untrusted host %s',
                    index, urlparse(url).hostname)
                continue
            values.append({
                'sequence': index,
                'media_url': url,
                'content_type': params.get('MediaContentType{}'.format(index)),
            })
        return values
