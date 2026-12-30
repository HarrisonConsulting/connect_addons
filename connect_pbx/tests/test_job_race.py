# -*- coding: utf-8 -*-
"""A voicemail and a parked call when another transaction changes the same rows."""
import base64
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import MagicMock, patch

from odoo import Command, fields
from odoo.service.model import retrying
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common_race import RaceCase
from odoo.addons.connect.tools.job import job_transaction, run_item


@tagged('post_install', '-at_install')
class TestArrivalRace(RaceCase):

    PARAMS = {'openai_api_key': False, 'recording_storage': 'odoo_filestore', 'park_timeout': 300}

    def setUp(self):
        super().setUp()
        with self.committed() as env:
            user = env['res.users'].with_context(no_reset_password=True).create({
                'name': self.tag, 'login': '%s@example.com' % self.tag, 'email': '%s@example.com' % self.tag})
            env['connect.user'].with_context(
                no_twilio_create=True, no_voicetel_create=True, default_client_enabled=False).create(
                {'user': user.id, 'voicemail_email_enabled': True})
            call = env['connect.call'].create(dict(
                self.call_values(), status='no-answer', called_users=[Command.set(user.ids)]))
            leg = env['connect.channel'].create({
                'call': call.id, 'sid': self.tag, 'status': 'in-progress', 'technical_direction': 'inbound'})
            self.user_id, self.call_id, self.leg_id = user.id, call.id, leg.id
            self.office = env.company.email
            env.company.email = 'office@example.com'

    def _remove(self):
        with self.committed() as env:
            env.company.email = self.office
            env['connect.park_slot'].search([('call', '=', self.call_id)]).write(
                {'call': False, 'caller_channel_sid': False, 'parked_by': False, 'parked_at': False,
                 'retrieve_leg_ref': False, 'retrieving_user': False, 'rang_back': False})
            env['mail.mail'].search([('email_to', 'like', self.tag)]).unlink()
        super()._remove()
        with self.committed() as env:
            user = env['res.users'].browse(self.user_id)
            user.connect_user.with_context(no_twilio_create=True, no_voicetel_create=True).unlink()
            # Every table that names a user is read.
            env.cr.execute('SET LOCAL statement_timeout = 0')
            user.unlink()

    def test_a_voicemail_step_that_loses_is_done_on_the_replay_and_the_email_goes_once(self):
        Call = type(self.env['connect.call'])
        queue = Call._queue_voicemail_storage

        def step(call):
            """Queue the download, while another transaction changes a leg this step writes."""
            self.arrive()
            call.channels.write({'duration': 9})
            queue(call)

        def callback():
            call = env['connect.call'].browse(self.call_id)
            call.write({'voicemail_url': 'https://carrier.test/voicemail', 'voicemail_duration': 9})
            call._on_voicemail_arrival(self.tag)
            tries.append(1)

        tries = []
        self.during = [lambda other: other['connect.channel'].browse(self.leg_id).write({'status': 'completed'})]
        with self.job() as env, mute_logger('odoo.sql_db', 'odoo.service.model'), \
                patch.object(Call, '_queue_voicemail_storage', step):
            retrying(callback, env)
        self.assertFalse(self.during)
        self.assertEqual(len(tries), 1, 'the callback that lost did not finish')
        with self.committed() as env:
            call = env['connect.call'].browse(self.call_id)
            self.assertTrue(call.voicemail_stage_id)
            self.assertTrue(call.voicemail_store_pending)
            self.assertEqual((call.channels.status, call.channels.duration), ('completed', 9))
            self.assertFalse(env['mail.mail'].search([('email_to', 'like', self.tag)]))

        def download(*_args, **_kwargs):
            self.arrive()
            return b'ID3', 'audio/mpeg'

        self.during = [lambda other: other['connect.call'].browse(self.call_id).write({'duration': 23})]
        Settings = type(self.env['connect.settings'])
        with self.job() as env, mute_logger('odoo.sql_db'), \
                patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media', side_effect=download) as get, \
                patch.object(Settings, '_is_trusted_media_url', return_value=True):
            env['connect.call']._cron_store_voicemails()
        get.assert_called_once()
        self.assertFalse(self.during)
        with self.committed() as env:
            call = env['connect.call'].browse(self.call_id)
            self.assertEqual(call.duration, 23)
            self.assertEqual(call.voicemail_attachment_id.raw, b'ID3')
            self.assertFalse(call.voicemail_store_pending)
            mail = env['mail.mail'].search([('email_to', 'like', self.tag)])
            self.assertEqual((len(mail), mail.state), (1, 'outgoing'))
            self.assertIn('/web/content/%d' % call.voicemail_attachment_id.id, mail.body_html)

    def _queued_voicemail(self, **recording):
        """A committed voicemail that waits for storage, and the recording it repeats. Returns the recording's id."""
        url = 'https://carrier.test/' + self.tag
        with self.committed() as env:
            row = env['connect.recording'].with_context(skip_transcription=True).create({
                'sid': self.tag, 'status': 'completed', 'media_url': url, 'call': self.call_id,
                'recording_attachment': False, **recording})
            env['connect.call'].browse(self.call_id).write({
                'voicemail_url': url, 'voicemail_sid': self.tag, 'voicemail_duration': 9,
                'voicemail_store_pending': True})
            return row.id

    @contextmanager
    def _carrier_audio(self, audio):
        """The carrier hands out AUDIO, after whatever happens during the download."""
        def download(*_args, **_kwargs):
            self.arrive()
            return audio, 'audio/mpeg'

        with patch.object(type(self.env['connect.settings']), '_is_trusted_media_url', return_value=True), \
                patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media', side_effect=download) as fetch:
            yield fetch

    def _run_storage(self):
        with self.committed() as env:
            env['connect.call'].browse(self.call_id).voicemail_store_at = False
        with self.job() as env, mute_logger('odoo.sql_db'):
            env['connect.call']._cron_store_voicemails()

    def test_card_data_silenced_during_the_download_is_stored_silenced(self):
        recording_id = self._queued_voicemail()

        def silenced(other):
            other['connect.recording'].browse(recording_id).with_context(recording_redaction=True).write({
                'redaction_state': 'silenced', 'recording_attachment': base64.b64encode(b'RIFF silenced')})

        self.during = [silenced]
        with self._carrier_audio(b'ID3 unsilenced') as fetch:
            with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
                self._run_storage()
            self.assertFalse(self.during)
            with self.committed() as env:
                call = env['connect.call'].browse(self.call_id)
                self.assertFalse(call.voicemail_attachment_id)
                self.assertTrue(call.voicemail_store_pending)
            self._run_storage()
        fetch.assert_called_once()
        with self.committed() as env:
            call = env['connect.call'].browse(self.call_id)
            self.assertFalse(call.voicemail_store_pending)
            self.assertEqual(call.voicemail_attachment_id.raw, b'RIFF silenced')
            self.assertFalse(env['ir.attachment'].search_count([
                ('res_model', '=', 'connect.call'), ('res_id', '=', self.call_id),
                ('id', '!=', call.voicemail_attachment_id.id)]))

    @contextmanager
    def _delete_job(self):
        """Yields a function that runs the delete job on one recording, and the list of deletes asked for."""
        Recording = type(self.env['connect.recording'])
        asked = []

        def run(recording_id):
            with self.job() as env, job_transaction(env), mute_logger('odoo.sql_db'):
                recording = env['connect.recording'].browse(recording_id)
                run_item(env, recording._work_carrier_copy, recording._carrier_copy_kept)

        with patch.object(Recording, '_provider_delete_enabled', return_value=True), \
                patch.object(Recording, '_provider_owns_copy', return_value=True), \
                patch.object(Recording, '_provider_delete_copy', side_effect=lambda: asked.append(1) or True):
            yield run, asked

    def test_the_delete_waits_for_a_download_that_is_under_way(self):
        recording_id = self._queued_voicemail(provider_delete_pending=True)
        with self._delete_job() as (delete, asked), self._carrier_audio(b'ID3 the voicemail'):
            def while_downloading(other):
                other['connect.recording'].browse(recording_id).recording_attachment = base64.b64encode(
                    b'ID3 the voicemail')
                other.cr.commit()
                delete(recording_id)

            self.during = [while_downloading]
            self._run_storage()
            self.assertFalse(self.during)
            self.assertFalse(asked, 'the voicemail had no copy yet')
            with self.committed() as env:
                self.assertEqual(
                    env['connect.call'].browse(self.call_id).voicemail_attachment_id.raw, b'ID3 the voicemail')
                self.assertTrue(env['connect.recording'].browse(recording_id).provider_delete_pending)
            delete(recording_id)
            self.assertEqual(asked, [1])
        with self.committed() as env:
            self.assertTrue(env['connect.recording'].browse(recording_id).provider_deleted_at)

    def _storage_ends_as_the_delete_steps_back(self, end):
        """END is committed after the delete job last read the rows and before it leaves the queue."""
        recording_id = self._queued_voicemail(
            recording_attachment=base64.b64encode(b'ID3 the voicemail'), provider_delete_pending=True)
        Recording = type(self.env['connect.recording'])
        lock = Recording._lock_with_voicemail

        def late(recording):
            self.arrive()
            lock(recording)

        self.during = [lambda other: end(other['connect.call'].browse(self.call_id))]
        with self._delete_job() as (delete, asked):
            with patch.object(Recording, '_lock_with_voicemail', late):
                delete(recording_id)
            self.assertFalse(self.during)
            self.assertFalse(asked)
            with self.committed() as env:
                self.assertTrue(env['connect.recording'].browse(recording_id).provider_delete_pending)
            delete(recording_id)
            self.assertEqual(asked, [1])
        with self.committed() as env:
            self.assertEqual(
                env['connect.call'].browse(self.call_id).voicemail_attachment_id.raw, b'ID3 the voicemail')

    def test_a_copy_stored_as_the_delete_steps_back_is_followed_by_the_delete(self):
        self._storage_ends_as_the_delete_steps_back(lambda call: call._store_queued_voicemail())

    def test_storage_that_gives_up_as_the_delete_steps_back_leaves_it_queued(self):
        self._storage_ends_as_the_delete_steps_back(lambda call: call._end_voicemail_storage())

    def test_a_caller_who_leaves_during_the_ring_back_is_not_kept_waiting(self):
        with self.committed() as env:
            slot = env['connect.park_slot'].search([('call', '=', False)], limit=1) or env[
                'connect.park_slot'].create({'name': 1})
            slot.write({'call': self.call_id, 'caller_channel_sid': self.tag, 'parked_by': self.user_id,
                        'parked_at': fields.Datetime.now() - timedelta(seconds=600)})
            slot_id = slot.id

        def ring(_carrier, *_args, **_kwargs):
            self.arrive()
            return 'LEG-ring-back'

        end = MagicMock()
        self.during = [lambda env: env['connect.park_slot'].browse(slot_id)._clear_slot()]
        with self.job() as env:
            Carrier = type(env['connect.carrier'])
            with patch.object(type(env['connect.park_slot']), '_carrier_provider', return_value='fake'), \
                    patch.object(Carrier, '_carrier_retrieve_call_fake', ring, create=True), \
                    patch.object(Carrier, '_carrier_end_leg_fake', end, create=True):
                env['connect.park_slot'].check_park_timeouts()
        self.assertFalse(self.during)
        end.assert_called_once_with('LEG-ring-back')
        with self.committed() as env:
            slot = env['connect.park_slot'].browse(slot_id)
            self.assertFalse(slot.call or slot.retrieve_leg_ref)
