from odoo import api, models

from odoo.addons.connect.tools.cron import wake_cron


class Recording(models.Model):
    _inherit = 'connect.recording'

    def _voicemail_without_copy(self):
        """The call whose voicemail repeats this recording and has no stored copy of its own."""
        self.ensure_one()
        return self.sudo().call.filtered(
            lambda call: not call.voicemail_recording_id and call._is_voicemail_audio(self)
            and not call._voicemail_stored())

    def _provider_delete_ready(self):
        """The carrier keeps its copy until the voicemail that repeats this recording has its own."""
        return super()._provider_delete_ready() and not self._voicemail_without_copy()

    def _ingest_archive_copy(self):
        """Give the voicemail its own copy too, from the audio our archive now holds.

        It waits for the silencing of card data, so only silenced audio is
        copied. A copy that cannot be made is tried again with the delete. While
        the storage job still has the voicemail, that job makes the copy and
        queues the delete again.
        """
        written = super()._ingest_archive_copy()
        if self.exists() and self._voicemail_without_copy().voicemail_store_pending:
            return written
        if self.exists() and self._archive_available() and super()._provider_delete_ready():
            self._voicemail_without_copy()._store_voicemail_as_attachment()
            if self._voicemail_without_copy():
                raise ValueError('The voicemail has no stored copy of its own yet')
        return written

    def _lock_with_voicemail(self):
        """Hold this recording and its call. Refused when either changed since the transaction began."""
        self.env.cr.execute('SELECT id FROM connect_recording WHERE id = %s FOR UPDATE', [self.id])
        self.env.cr.execute(
            'SELECT id FROM connect_call WHERE id = (SELECT "call" FROM connect_recording WHERE id = %s) FOR SHARE',
            [self.id])

    def _await_provider_delete(self):
        """Leave the queue only while the storage job, which queues the delete again, has the voicemail."""
        if self.exists():
            self._lock_with_voicemail()
            waiting = self._voicemail_without_copy()
            if (waiting and not waiting.voicemail_store_pending and self._archive_available()
                    and super()._provider_delete_ready()):
                wake_cron(self.env, self._carrier_cron)
                return
        super()._await_provider_delete()

    def _refresh_kept_copies(self):
        """The voicemail's own copy takes the silenced audio as well."""
        super()._refresh_kept_copies()
        for rec in self:
            call = rec.sudo().call
            if call and not call.voicemail_recording_id and call._is_voicemail_audio(rec) \
                    and call._voicemail_stored():
                call._overwrite_voicemail_copy(rec._read_audio_bytes())

    def _remove_processed_audio(self):
        """The last copy of a voicemail outlives its transcription."""
        if self.provider_deleted_at and self._voicemail_without_copy():
            return False
        return super()._remove_processed_audio()

    @api.model
    def _cron_transcribe_recordings(self, limit=20):
        """The transcription job also writes the voicemails a person asked for."""
        result = super()._cron_transcribe_recordings(limit)
        self.env['connect.call']._transcribe_requested_voicemails()
        return result
