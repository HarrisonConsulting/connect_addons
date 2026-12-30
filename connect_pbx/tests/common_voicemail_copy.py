"""A voicemail whose carrier copy goes away, for each place our copies are kept."""
import re
from unittest.mock import MagicMock, patch

import requests

from odoo import Command

from odoo.addons.connect_pbx.models.call import MAX_STORE_ATTEMPTS

AUDIO = b'ID3 the voicemail'
SID = 'RE' + 'a' * 32
URL = 'https://carrier.test/' + SID


class FakeCarrier:
    """The carrier's media host, and what it was asked to delete."""

    def __init__(self):
        self.audio = {URL: AUDIO}
        self.redirects = {}
        self.away = False
        self.during = None

    def get(self, url, **_options):
        if self.during:
            during, self.during = self.during, None
            during()
        if self.away:
            raise requests.ConnectionError('carrier away')
        response = MagicMock(headers={}, content=b'')
        response.__enter__.return_value = response
        if url in self.redirects:
            response.status_code, response.headers = 302, {'Location': self.redirects[url]}
            response.content = b'<html>moved</html>'
        elif url in self.audio:
            response.status_code, response.content = 200, self.audio[url]
        else:
            response.status_code = 404
            response.raise_for_status.side_effect = requests.HTTPError('404')
        response.iter_content.side_effect = lambda *_args, **_kwargs: iter([response.content])
        return response


class VoicemailCopyMixin:
    """The tests of both storages. A class names STORAGE and how to read its fake bucket."""

    STORAGE = 'odoo_filestore'
    allow_inherited_tests_method = True

    def setUp(self):
        super().setUp()
        self.settings = self.env['connect.settings'].search([], limit=1) or self.env['connect.settings'].create({})
        self._configure()
        self.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)
        for name, value in (('recording_storage', self.STORAGE), ('delete_provider_recording', True),
                            ('proxy_recordings', False), ('openai_api_key', False)):
            self.settings.sudo().set_param(name, value)
        self.carrier = FakeCarrier()
        Recording, Settings = type(self.env['connect.recording']), type(self.settings)
        for patcher in (
                patch('requests.get', self.carrier.get),
                patch.object(Settings, '_is_trusted_media_url', return_value=True),
                patch.object(Settings, '_get_media_auth', return_value=('user', 'secret')),
                patch.object(Recording, '_provider_owns_copy', autospec=True, return_value=True),
                patch.object(Recording, '_provider_delete_copy', autospec=True,
                             side_effect=lambda rec: self.carrier.audio.pop(rec.media_url, True) and True),
                patch.object(type(self.env['ir.cron']), '_commit_progress', autospec=True, return_value=60.0)):
            self.startPatcher(patcher)
        self.owner = self.env['res.users'].create({
            'name': 'vm_reader', 'login': 'vm_reader', 'password': 'vm_reader',
            'group_ids': [Command.set([
                self.env.ref('base.group_user').id, self.env.ref('connect.group_user').id])]})
        self.call = self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'no-answer', 'caller_user': self.owner.id})

    def _configure(self):
        """Prepare the storage under test."""

    def _bucket(self, url):
        return None

    def _report_recording(self, sid=SID):
        return self.env['connect.recording'].with_context(skip_transcription=True).create({
            'sid': sid, 'status': 'completed', 'call': self.call.id,
            'media_url': 'https://carrier.test/' + sid})

    def _leave_voicemail(self, sid=SID):
        self.call.write({'voicemail_url': 'https://carrier.test/' + sid, 'voicemail_duration': 4})
        self.call._on_voicemail_arrival(sid)
        self._store_voicemails()

    def _store_voicemails(self):
        """Run the storage job, with every wait over."""
        self.call.voicemail_store_at = False
        self.env['connect.call']._cron_store_voicemails()

    def _run_jobs(self):
        """The delete job runs first, and again once the recording and the voicemail are stored."""
        Recording = self.env['connect.recording']
        Recording._cron_delete_provider_recordings()
        if hasattr(Recording, '_cron_store_recordings'):
            Recording._cron_store_recordings()
        self._store_voicemails()
        Recording.search([('provider_delete_next_at', '!=', False)]).provider_delete_next_at = False
        Recording._cron_delete_provider_recordings()
        self.env.invalidate_all()

    def _heard(self, url):
        """What a person hears at URL, or None."""
        if url.startswith('/'):
            self.authenticate('vm_reader', 'vm_reader')
            response = self.url_open(url)
            return response.content if response.status_code == 200 else None
        return self._bucket(url) or self.carrier.audio.get(url)

    def _assert_everywhere(self, audio=AUDIO):
        call = self.call
        call.invalidate_recordset()
        source = re.search('src="([^"]+)"', str(call.voicemail_widget))
        self.assertTrue(source, 'the player has a source')
        self.assertEqual(self._heard(source[1].replace('&amp;', '&')), audio, 'the player')
        self.assertEqual(self._heard(call._get_voicemail_listen_url()), audio, 'the email link')
        path = call._download_voicemail_audio()
        with open(path, 'rb') as media:
            self.assertEqual(media.read(), audio, 'the transcription')

    def _remove_at_carrier(self):
        self.call.voicemail_url = False
        self.call.recording_ids.write({'media_url': False, 'status': 'deleted'})

    def test_a_copy_that_finishes_after_the_carrier_removed_the_audio_is_kept(self):
        self._report_recording()
        self.carrier.during = self._remove_at_carrier
        self._leave_voicemail()
        self.carrier.audio.clear()
        self.assertTrue(self._own_copy())
        self.assertEqual(self.call.voicemail_url, URL)
        self._assert_everywhere()

    def test_a_removed_voicemail_does_not_take_the_audio_of_the_one_before_it(self):
        self._report_recording()
        later = 'RE' + 'b' * 32

        def another_arrives():
            self._report_recording(later)
            self.call.voicemail_sid = later
            self._remove_at_carrier()
        self.carrier.during = another_arrives
        self._leave_voicemail()
        self.assertFalse(self._own_copy() or self.call.voicemail_url)

    def _own_copy(self):
        return bool(self.call.voicemail_attachment_id)

    def test_a_first_store_that_fails_is_made_good_before_the_delete(self):
        self._report_recording()
        self.carrier.away = True
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail()
        link = self.call._get_voicemail_listen_url()
        self.assertFalse(self._own_copy())
        self.carrier.away = False
        Call = type(self.call)
        with patch.object(Call, '_notify_voicemail_new') as notice, \
                patch.object(Call, '_send_voicemail_email') as email:
            self._run_jobs()
        notice.assert_not_called()
        email.assert_not_called()
        self.assertFalse(self.carrier.audio, 'the carrier copy was deleted')
        self.assertTrue(self._own_copy())
        self._assert_everywhere()
        self.assertEqual(self._heard(link), AUDIO, 'a link that was sent before the delete')

    def test_a_stored_voicemail_plays_after_the_delete(self):
        self._report_recording()
        self._leave_voicemail()
        self.assertTrue(self._own_copy())
        self._run_jobs()
        self.assertFalse(self.carrier.audio, 'the carrier copy was deleted')
        self._assert_everywhere()

    def test_a_recording_reported_and_deleted_before_its_voicemail(self):
        self._report_recording()
        self._run_jobs()
        self.assertFalse(self.carrier.audio, 'nothing says yet that it is a voicemail')
        self._leave_voicemail()
        self.assertTrue(self._own_copy())
        self._assert_everywhere()

    def _storage_fails(self):
        return patch.object(type(self.call), '_store_voicemail_as_attachment', side_effect=ValueError('full'))

    def test_the_carrier_copy_stays_while_the_voicemail_waits_for_storage(self):
        recording = self._report_recording()
        self.carrier.away = True
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail()
        self.carrier.away = False
        with self._storage_fails(), self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._run_jobs()
        self.assertTrue(self.carrier.audio)
        self.assertTrue(self.call.voicemail_store_pending, 'it is tried again')
        self.assertFalse(recording.provider_delete_error, 'waiting is not a failed delete')
        self._assert_everywhere()
        self._run_jobs()
        self.assertFalse(self.carrier.audio)
        self._assert_everywhere()

    def test_the_delete_job_makes_the_copy_once_storage_has_given_up(self):
        recording = self._report_recording()
        self.carrier.away = True
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail()
        self.carrier.away = False
        self.call.voicemail_store_attempts = MAX_STORE_ATTEMPTS - 1
        with self._storage_fails(), \
                self.assertLogs('odoo.addons.connect_pbx.models.call', 'ERROR'), \
                self.assertLogs('odoo.addons.connect.models.carrier_copy', 'WARNING'):
            self._run_jobs()
        self.assertFalse(self.call.voicemail_store_pending)
        self.assertTrue(self.carrier.audio)
        self.assertTrue(recording.provider_delete_pending, 'it is tried again')
        self._assert_everywhere()
        self._run_jobs()
        self.assertFalse(self.carrier.audio)
        self.assertTrue(self._own_copy())
        self._assert_everywhere()

    def test_a_delete_with_nothing_archived_leaves_the_queue(self):
        recording = self._report_recording()
        self.call.write({'voicemail_url': URL, 'voicemail_sid': SID})
        recording.provider_delete_pending = True
        self.settings.sudo().set_param('recording_storage', 'twilio')
        self.env['connect.recording']._cron_delete_provider_recordings()
        self.assertFalse(recording.provider_delete_pending)
        self.assertFalse(recording.provider_delete_error)
        self.assertTrue(self.carrier.audio)

    def test_a_copy_made_later_queues_the_delete_again(self):
        recording = self._report_recording()
        self.carrier.away = True
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail()
        self.carrier.away = False
        with self._storage_fails(), self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._run_jobs()
        self.assertFalse(recording.provider_delete_pending)
        self.call._store_voicemail_as_attachment()
        self.assertTrue(recording.provider_delete_pending)
        self._run_jobs()
        self.assertFalse(self.carrier.audio)

    def _deleted_long_ago(self):
        """A voicemail with no copy of its own, whose recording was archived and deleted at the carrier."""
        recording = self._report_recording()
        self._run_jobs()
        self.assertTrue(recording.provider_deleted_at)
        self.call.write({'voicemail_url': URL, 'voicemail_duration': 4})
        self.assertFalse(self._own_copy() or self.call.voicemail_sid)
        return recording

    def test_a_carrier_copy_deleted_before_the_update_plays_from_the_recording(self):
        recording = self._deleted_long_ago()
        self.assertEqual(self._heard('/connect/voicemail/%d' % self.call.id), AUDIO)
        self._assert_everywhere()
        self.assertFalse(recording._remove_processed_audio(), 'the last copy stays')
        self.assertTrue(recording.exists())
        self._assert_everywhere()

    def _assert_heard_by_the_permitted_user_only(self):
        """The caller hears the kept copy. Nobody without access to the call does."""
        self.assertFalse(self.carrier.audio, 'only a kept copy can answer')
        self.call.voicemail_box_id = self.env['connect.voicemail_box'].create({'name': 'A box of others'})
        urls = ['/connect/voicemail/%d' % self.call.id]
        if self.call.voicemail_attachment_id:
            urls.append('/web/content/%d?download=false' % self.call.voicemail_attachment_id.id)
        for url in urls:
            self.assertEqual(self._heard(url), AUDIO, url)
        for login, groups in (
                ('vm_outside_the_box', ('base.group_user', 'connect.group_user')),
                ('vm_without_connect', ('base.group_user',)),
                ('vm_portal', ('base.group_portal',))):
            self.env['res.users'].create({
                'name': login, 'login': login, 'password': login,
                'group_ids': [Command.set([self.env.ref(group).id for group in groups])]})
            self.authenticate(login, login)
            for url in urls:
                response = self.url_open(url, allow_redirects=False)
                self.assertEqual(response.status_code, 404, (login, url))
                self.assertNotIn(AUDIO, response.content, (login, url))

    def test_the_stored_copy_is_heard_by_the_permitted_user_only(self):
        self._leave_voicemail()
        self.assertTrue(self._own_copy())
        self.carrier.audio.clear()
        self._assert_heard_by_the_permitted_user_only()

    def test_the_recording_behind_it_is_heard_by_the_permitted_user_only(self):
        self._deleted_long_ago()
        self._assert_heard_by_the_permitted_user_only()

    def _silence(self, recording):
        """The redaction job, with the silenced audio it would make."""
        recording.redaction_state = 'pending'
        Recording = type(recording)
        with patch.object(Recording, '_redaction_spans', return_value=[(0, 1)]), \
                patch.object(Recording, '_silenced_audio', return_value=(b'RIFF silenced', 'note')):
            self.env['connect.recording']._cron_redact_recordings()
        self.assertEqual(recording.redaction_state, 'silenced')

    def test_a_copy_made_after_card_data_was_found_is_the_silenced_one(self):
        recording = self._report_recording()
        self.carrier.away = True
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail()
        self.carrier.away = False
        recording.card_span_ids = [Command.create({'start_ms': 0, 'end_ms': 1, 'reason': 'pan'})]
        recording._mark_redaction_pending()
        self._run_jobs()
        self.assertEqual(recording.redaction_state, 'pending')
        self.assertTrue(self.carrier.audio, 'the carrier copy stays while silencing is pending')
        self.assertFalse(self._own_copy(), 'the audio is not silenced yet')
        self.call._store_voicemail_as_attachment()
        self.assertFalse(self._own_copy(), 'nor is the audio at the carrier')
        self._silence(recording)
        self._run_jobs()
        self.assertFalse(self.carrier.audio)
        self.assertTrue(self._own_copy())
        self._assert_everywhere(b'RIFF silenced')

    def _find_card_data_during_the_download(self, find):
        recording = self._report_recording()
        self.carrier.during = lambda: find(recording)
        self._leave_voicemail()
        self.assertIsNone(self.carrier.during, 'the download took place')
        self.assertFalse(self._own_copy())
        self.assertFalse(self._bucket_holds(AUDIO), 'the uploaded object is gone')
        if recording.redaction_state == 'pending':
            self._silence(recording)
        self._run_jobs()
        self.assertTrue(self._own_copy())
        self.assertFalse(self._bucket_holds(AUDIO))
        self._assert_everywhere(b'RIFF silenced')

    def _bucket_holds(self, audio):
        return False

    def test_card_data_found_and_silenced_during_the_download(self):
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._find_card_data_during_the_download(self._silence)

    def test_card_data_found_during_the_download_and_silenced_later(self):
        self._find_card_data_during_the_download(
            lambda recording: recording.write({'redaction_state': 'pending'}))

    def test_a_copy_made_before_card_data_was_found_is_silenced_with_the_recording(self):
        recording = self._report_recording()
        self._leave_voicemail()
        self._run_jobs()
        self._assert_everywhere()
        self._silence(recording)
        self._assert_everywhere(b'RIFF silenced')

    def test_a_redirect_is_never_stored_as_audio(self):
        self.carrier.audio = {'https://carrier.test/moved': AUDIO}
        self.carrier.redirects = {URL: 'https://carrier.test/moved'}
        self._leave_voicemail()
        self._assert_everywhere()
        self.call.write({'voicemail_url': False})
        endless = 'RE' + 'c' * 32
        self.carrier.redirects = {'https://carrier.test/' + endless: 'https://carrier.test/' + endless}
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail(endless)
        self.assertFalse(self._own_copy())

    def test_a_second_voicemail_does_not_play_the_first(self):
        self._report_recording()
        self._leave_voicemail()
        self._run_jobs()
        second = 'RE' + 'b' * 32
        self.carrier.audio = {'https://carrier.test/' + second: b'ID3 the second'}
        self._report_recording(second)
        self.carrier.away = True
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
            self._leave_voicemail(second)
        self.carrier.away = False
        self._run_jobs()
        self.assertFalse(self.carrier.audio)
        self._assert_everywhere(b'ID3 the second')
