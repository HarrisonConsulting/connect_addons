"""Audio removed at Twilio while Connect still has to archive it."""
import base64
import io
import wave
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.addons.connect.compat import binary_content
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from .audio_common import AudioCommon
from .common import response

AUDIO = b'ID3 the audio'
TWILIO_LOG = 'odoo.addons.connect_twilio.models.recording_access'
CARRIER_LOG = 'odoo.addons.connect.models.carrier_copy'


def tone(seconds=4):
    """A short WAV file that is nowhere silent."""
    media = io.BytesIO()
    with wave.open(media, 'wb') as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b'\x7f\x7f' * 8000 * seconds)
    return media.getvalue()


@tagged('post_install', '-at_install')
class TestArchiveQueue(AudioCommon):

    def setUp(self):
        super().setUp()
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        for name, value in (('recording_storage', 'odoo_filestore'), ('delete_provider_recording', True)):
            self.settings.sudo().set_param(name, value)
        self.settings.twilio_delete_recordings = True
        self.media = self.startPatcher(patch('requests.get', side_effect=self._answer))
        self.status = 200
        self.content = AUDIO
        self.during = None

    def _answer(self, url, **_options):
        """What Twilio's media host answers, once anything that happens during the download is done."""
        status = self.status
        if self.during:
            during, self.during = self.during, None
            during()
        if status is None:
            raise requests.ConnectionError('away')
        answer = MagicMock(headers={}, status_code=status, content=self.content)
        answer.__enter__.return_value = answer
        answer.iter_content.side_effect = lambda *_args, **_kwargs: iter([self.content])
        return answer

    def _queued(self, voicemail=False):
        rec = self._record(voicemail, source='RecordVerb') if voicemail else self._record()
        self.assertTrue(rec.provider_delete_pending)
        return rec

    def _remove(self, rec):
        """Twilio's own history reports that the audio was deleted there."""
        self.http.side_effect = [response({'recordings': [dict(self.audio, status='deleted')]})]
        self.call.action_twilio_recover_audio()
        self.http.side_effect = []

    def _press(self, rec):
        """Press Remove from Twilio. Returns the refusal, or None when the audio was deleted there."""
        self.http.reset_mock()
        self.http.side_effect = [response(self.audio), response(status=204)]
        try:
            rec.action_twilio_remove_audio()
        except UserError as refusal:
            self.assertNotIn('DELETE', [call.args[0] for call in self.http.call_args_list])
            self.assertFalse(rec.twilio_audio_deleted)
            self.assertIn('Nothing was deleted. Connect has no verified copy', str(refusal))
            return str(refusal)
        self.assertEqual(self.http.call_args.args[0], 'DELETE')
        return None

    def _run(self):
        self.records.search([('provider_delete_next_at', '!=', False)]).provider_delete_next_at = False
        self.records._cron_delete_provider_recordings()

    def _assert_removed(self, rec):
        """REC is out of the queue for good and says why it has no audio."""
        self.assertTrue(rec.twilio_audio_deleted)
        self.assertFalse(rec.provider_delete_pending or rec.provider_delete_error or rec.recording_attachment)
        rec.invalidate_recordset(['recording_widget'])
        self.assertIn('removed at Twilio', rec.with_user(self.owner).recording_widget)
        self.media.reset_mock()
        self.http.reset_mock()
        self._run()
        self.media.assert_not_called()
        self.http.assert_not_called()

    def test_the_button_refuses_until_our_copy_is_verified(self):
        with mute_logger(TWILIO_LOG):
            rec = self._queued()
            self.assertIn('on its way', self._press(rec))
            self.status = 403
            with self.assertLogs(CARRIER_LOG, 'WARNING'):
                self._run()
            self.assertRegex(self._press(rec), 'last attempt .* answered HTTP 403.* tries again by itself')
            rec.provider_delete_pending = False
            self.assertRegex(self._press(rec), 'could not be copied: .* answered HTTP 403.* Save a copy now')
            rec.provider_delete_error = False
            self.assertIn('No copy has been asked for. Use Save a copy now', self._press(rec))
            rec.twilio_audio_state = 'review'
            self.assertIn('withheld', self._press(rec))
            rec.write({'twilio_audio_state': 'available', 'recording_attachment': base64.b64encode(AUDIO)})
            self.env.flush_all()
            self.env.cr.execute(
                "UPDATE ir_attachment SET checksum = 'other' WHERE res_model = 'connect.recording' AND res_id = %s",
                [rec.id])
            self.env['ir.attachment'].invalidate_model(['checksum'])
            self.assertIn('cannot be read back intact', self._press(rec))
            rec.recording_attachment = base64.b64encode(AUDIO + b'!')
        self.assertIsNone(self._press(rec))
        self.assertTrue(rec.twilio_audio_deleted)
        self.assertEqual(binary_content(rec.recording_attachment), AUDIO + b'!')

    def test_saving_one_copy_deletes_nothing_and_changes_no_setting(self):
        self.settings.sudo().set_param('delete_provider_recording', False)
        rec, other = self._record(), self.records.create({
            'sid': 'RE' + '9' * 32, 'status': 'completed', 'media_url': self.url[:-34] + 'RE' + '9' * 32})
        self.assertTrue(rec.can_save_copy and other.can_save_copy)
        with self.assertRaises(AccessError):
            rec.with_user(self.owner).action_save_copy()
        self.http.reset_mock()
        admin = new_test_user(self.env, login='copy_admin', groups='base.group_user,connect.group_admin')
        rec.with_user(admin).action_save_copy()
        self.media.assert_not_called()
        self.assertFalse(rec.can_save_copy)
        self._run()
        self.http.assert_not_called()
        self.assertEqual(binary_content(rec.recording_attachment), AUDIO)
        self.assertFalse(rec.provider_delete_pending or rec.provider_deleted_at or rec.can_save_copy)
        self.assertFalse(other.recording_attachment or other.provider_delete_pending)
        self.assertFalse(self.settings.sudo().get_param('delete_provider_recording'))
        with self.assertRaises(UserError):
            rec.with_user(admin).action_save_copy()
        self.assertIsNone(self._press(rec))

    def test_audio_the_history_reports_deleted_leaves_the_queue(self):
        rec = self._queued()
        self._remove(rec)
        self._assert_removed(rec)

    def test_audio_removed_at_twilio_itself_leaves_the_queue(self):
        for answer in (response(status=404), response(dict(self.audio, status='deleted'))):
            with self.subTest(status=answer.status_code):
                rec = self._queued()
                self.status = 404
                self.http.side_effect = [answer]
                self._run()
                self._assert_removed(rec)
                rec.unlink()

    def test_audio_twilio_still_holds_is_tried_again(self):
        rec = self._queued()
        self.status = 404
        self.http.side_effect = [response(self.audio)]
        with self.assertLogs(CARRIER_LOG, 'WARNING'):
            self._run()
        self.assertTrue(rec.provider_delete_pending)
        self.assertEqual(rec.provider_delete_attempts, 1)
        self.assertFalse(rec.twilio_audio_deleted)
        self.status = 200
        self.http.side_effect = [response(status=204)]
        self._run()
        self.assertEqual(binary_content(rec.recording_attachment), AUDIO)
        self.assertTrue(rec.provider_deleted_at)

    def test_another_account_or_region_does_not_answer_for_the_audio(self):
        for field, value in (('twilio_account_sid', 'AC' + '3' * 32), ('twilio_audio_region', 'ie1')):
            with self.subTest(field=field):
                rec = self._queued()
                rec[field] = value
                self.status = 404
                self.http.reset_mock()
                with self.assertLogs(CARRIER_LOG, 'WARNING'):
                    self._run()
                self.http.assert_not_called()
                self.assertTrue(rec.provider_delete_pending)
                self.assertFalse(rec.twilio_audio_deleted)
                rec.unlink()

    def test_a_copy_that_finishes_after_the_removal_is_kept(self):
        for voicemail in (False, True):
            with self.subTest(voicemail=voicemail):
                rec = self._queued(voicemail)
                address = rec.media_url
                self.during = lambda: self._remove(rec)
                self.http.side_effect = []
                self._run()
                self.assertTrue(rec.twilio_audio_deleted)
                self.assertEqual(binary_content(rec.recording_attachment), AUDIO)
                self.assertEqual((rec.status, rec.twilio_audio_state, rec.media_url),
                                 ('completed', 'available', address))
                if voicemail:
                    self.assertEqual(self.call.voicemail_url, address)
                rec.invalidate_recordset(['recording_widget'])
                self.assertIn('<audio', rec.with_user(self.owner).recording_widget)
                if not voicemail:
                    self.http.side_effect = [response(status=404)]
                    self._run()
                    self.assertTrue(rec.provider_deleted_at)
                    self.assertFalse(rec.provider_delete_pending)
                rec.unlink()

    def test_a_download_that_fails_after_the_removal_does_not_return_to_the_queue(self):
        rec = self._queued()
        self.status = None
        self.during = lambda: self._remove(rec)
        with self.assertLogs(CARRIER_LOG, 'WARNING'):
            self._run()
        self._assert_removed(rec)

    def test_audio_withheld_and_then_removed_is_not_kept(self):
        rec = self._queued()

        def withhold_and_remove():
            rec.write({'twilio_review_required': True, 'twilio_audio_state': 'review'})
            self._remove(rec)
        self.during = withhold_and_remove
        self._run()
        self._assert_removed(rec)

    def _silence_cron(self, rec):
        rec.redaction_next_at = fields.Datetime.now()
        self.records._cron_redact_recordings()

    def _marked(self):
        """A queued recording with a pause to silence."""
        rec = self._queued()
        rec.start_time = fields.Datetime.now()
        for kind, second in (('pause', 1), ('resume', 2)):
            self.env['connect.recording.mark'].create({
                'call': self.call.id, 'channel': self.leg.id, 'kind': kind,
                'occurred_at': rec.start_time + timedelta(seconds=second)})
        rec._mark_redaction_pending()
        self.assertEqual(rec.redaction_state, 'pending')
        return rec

    def _assert_silencing_over(self, rec):
        self.assertEqual((rec.redaction_state, rec.redaction_next_at), ('none', False))
        self._assert_removed(rec)
        for _run in range(2):
            self.records._cron_redact_recordings()
        self.media.assert_not_called()
        self.assertEqual(rec.redaction_state, 'none')

    def test_a_removal_ends_the_silencing(self):
        rec = self._marked()
        self._remove(rec)
        self._assert_silencing_over(rec)
        self.env['connect.recording.mark'].create({
            'call': self.call.id, 'kind': 'stop', 'occurred_at': rec.start_time + timedelta(seconds=3)})
        self.assertEqual(rec.redaction_state, 'none')

    def test_silencing_finds_the_audio_gone_when_nothing_else_asks(self):
        rec = self._marked()
        self.settings.sudo().set_param('delete_provider_recording', False)
        rec.provider_delete_pending = False
        self.status = 404
        self.http.side_effect = [response(self.audio)]
        self._silence_cron(rec)
        self.assertEqual(rec.redaction_state, 'failed')
        self.assertFalse(rec.twilio_audio_deleted)
        self.http.side_effect = [response(status=404)]
        self._silence_cron(rec)
        self._assert_silencing_over(rec)

    def test_a_silencing_that_fails_after_the_removal_is_not_due_again(self):
        rec = self._marked()
        self.status = None
        self.during = lambda: self._remove(rec)
        self._silence_cron(rec)
        self.assertEqual((rec.redaction_state, rec.redaction_next_at), ('none', False))

    def test_a_silenced_copy_that_finishes_after_the_removal_plays(self):
        self.content = tone()
        rec = self._marked()
        self.during = lambda: self._remove(rec)
        self._silence_cron(rec)
        self.assertEqual((rec.redaction_state, rec.status, rec.twilio_audio_state),
                         ('silenced', 'completed', 'available'))
        kept = binary_content(rec.recording_attachment)
        self.assertTrue(kept.startswith(b'RIFF') and kept != self.content)
        rec.invalidate_recordset(['recording_widget'])
        self.assertIn('<audio', rec.with_user(self.owner).recording_widget)

    def test_a_late_copy_is_silenced_afterwards(self):
        self.content = tone()
        rec = self._marked()
        self.during = lambda: self._remove(rec)
        self._run()
        self.assertEqual((rec.redaction_state, rec.status), ('pending', 'completed'))
        self._silence_cron(rec)
        self.assertEqual(rec.redaction_state, 'silenced')

    def test_a_removal_leaves_the_copy_we_hold(self):
        rec = self._queued()
        self.http.side_effect = [response(status=204)]
        self._run()
        self.assertTrue(rec.provider_deleted_at)
        rec.provider_deleted_at = False
        self._remove(rec)
        self.assertEqual(binary_content(rec.recording_attachment), AUDIO)
        self.assertEqual(rec.twilio_audio_state, 'available')

    def test_a_late_report_without_audio_changes_nothing(self):
        rec = self._queued()
        for status in ('absent', 'failed', 'deleted'):
            self.webhook.on_recording_status(dict(self.form, RecordingStatus=status))
            self.assertTrue(rec.provider_delete_pending)
            self.assertEqual((rec.status, rec.twilio_audio_deleted), ('completed', False))
