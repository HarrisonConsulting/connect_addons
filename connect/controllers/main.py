import json
import logging

from werkzeug.exceptions import NotFound
from odoo import http
from odoo.api import SUPERUSER_ID
from odoo.exceptions import AccessError
from odoo.addons.connect.models.carrier_copy import redact_urls
from odoo.addons.connect.models.media_fetch import (
    RECORDING_MAX_BYTES, audio_content_type, fetch_trusted_media, sniffed_audio_type)

logger = logging.getLogger(__name__)


class ConnectController(http.Controller):

    @http.route('/connect/transcript', methods=['POST'], type='jsonrpc',
                auth='public', csrf=False)
    def upload_transcript(self):
        data = json.loads(http.request.httprequest.get_data(as_text=True))
        token = data.get('transcription_token') if isinstance(data, dict) else None
        if not token:
            raise NotFound()
        recording = http.request.env['connect.recording'].with_user(
            http.request.env.ref('connect.user_connect_webhook'))
        rec = recording.search([
            ('transcription_token', '=', token),
        ], limit=2)
        if len(rec) != 1:
            raise NotFound()
        rec.with_user(SUPERUSER_ID).update_transcript(data)
        return True

    @http.route('/connect/recording/<int:record_id>', type='http', auth='user')
    def serve_recording(self, record_id):
        """Send a recording from our archive, else proxy the carrier copy.

        The record rule decides who may read the archived copy.
        """
        recording = http.request.env['connect.recording'].browse(record_id)
        try:
            if not recording.exists():
                return http.Response(status=404)
            recording.check_access('read')
        except AccessError:
            return http.Response(status=404)
        return self._recording_response(recording.sudo())

    def _recording_response(self, recording):
        """Audio of a recording the caller is already authorized to hear."""
        if recording._archive_available():
            data = self._archived_audio(recording)
            if data is not None:
                return self._media_response(data, recording._stored_content_type(data))
        if not recording.media_url:
            return http.Response(status=404)
        media_url = recording._get_media_download_url()
        if not media_url:
            return http.Response(status=404)
        return self._serve_media(media_url, 'recording-{}'.format(recording.id))

    def _archived_audio(self, recording):
        """Read the archived audio through the shared media seam, or None when it cannot be read.

        Storage add-ons answer on _fetch_media_to, so this serves the copy
        wherever it lives. The log carries the record id only.
        """
        try:
            return recording._download_recording_bytes()
        except Exception as error:
            logger.error('Archived audio of recording %s cannot be read: %s',
                         recording.id, type(error).__name__)
            return None

    @http.route('/connect/voicemail/<int:record_id>', type='http', auth='user')
    def serve_voicemail(self, record_id):
        call = http.request.env['connect.call'].browse(record_id)
        try:
            if not call.exists():
                return http.Response(status=404)
            call.check_access('read')
        except AccessError:
            return http.Response(status=404)
        if not call.voicemail_url:
            return http.Response(status=404)
        recording = call.sudo().voicemail_recording_id
        if recording:
            return self._recording_response(recording)
        kept = call.sudo()._kept_voicemail_audio()
        if kept:
            return self._media_response(kept, sniffed_audio_type(kept) or 'audio/mpeg')
        media_url = call._get_voicemail_download_url()
        if not media_url:
            return http.Response(status=404)
        return self._serve_media(media_url, 'voicemail-{}'.format(call.id))

    @http.route('/connect/message/media/<int:media_id>', type='http', auth='user')
    def serve_message_media(self, media_id):
        """Send a message attachment from our archive.

        The record rule decides who may read it. A type the browser may not
        render inline is sent as a download, so a sender-chosen type cannot
        run script in our origin.
        """
        media = http.request.env['connect.message.media'].browse(media_id)
        try:
            if not media.exists():
                return http.Response(status=404)
            media.check_access('read')
        except AccessError:
            return http.Response(status=404)
        try:
            data, _content_type = media.sudo()._media_bytes()
        except Exception:
            logger.exception('Cannot read message media %s', media_id)
            return http.Response(status=404)
        served = media._served_type()
        if served:
            return self._media_response(data, served)
        return self._media_response(
            data, 'application/octet-stream',
            download_name=media.filename or 'media-{}'.format(media.id))

    def _media_response(self, data, content_type, download_name=None):
        """Send bytes with HTTP Range support, so Safari and iOS can play audio and video.

        A download name sends the bytes as an attachment.
        """
        stream = http.Stream(
            type='data', data=data, mimetype=content_type, size=len(data),
            download_name=download_name, as_attachment=bool(download_name),
            etag=False)
        response = stream.get_response()
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    def _serve_media(self, media_url, name):
        """Proxy provider media to the browser.

        The fetch checks https and a trusted host on every hop and sends
        credentials only to the first host. A failure here is invisible in the
        UI -- the audio element just reports a 0-second recording -- so say
        what went wrong in the log, with the host only, instead of answering a
        bare 404.
        """
        settings = http.request.env['connect.settings'].sudo()
        try:
            content, content_type = fetch_trusted_media(
                settings, media_url, max_bytes=RECORDING_MAX_BYTES)
        except Exception as error:
            logger.error(
                'Media for %s is unreachable: %s. The player will show a '
                '0-second recording until it is reachable.', name, redact_urls(str(error)))
            return http.Response(status=502)
        return self._media_response(content, audio_content_type(content_type))

    @http.route('/connect/<string:uid>/', methods=['GET'], type='http',
                auth='public', csrf=False)
    def health_check(self, uid):
        instance_uid = http.request.env['connect.settings'].get_param('instance_uid')
        return "True" if uid == instance_uid else "False"
