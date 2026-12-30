# -*- coding: utf-8 -*-
"""Voicemail arrival filing and the backlog backfill."""

import base64
import importlib.util
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.modules.module import get_module_path
from odoo.service.model import get_public_method
from odoo.tests import tagged

from odoo.addons.connect.tests.common import ConnectTestCase

SID_A = 'RE' + 'a' * 32
SID_B = 'RE' + 'b' * 32
ACCOUNT = 'AC' + '0' * 32
URL_A = 'https://api.twilio.com/2010-04-01/Accounts/%s/Recordings/%s' % (ACCOUNT, SID_A)
CALL = 'odoo.addons.connect_pbx.models.call.Call'


def _make_user(env, name, login):
    return env['res.users'].create({
        'name': name, 'login': login, 'email': login,
        'group_ids': [(4, env.ref('connect.group_user').id)],
    })


@tagged('post_install', '-at_install')
class TestVoicemailArrival(ConnectTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Call = cls.env['connect.call']
        cls.Stage = cls.env['connect.voicemail_stage']
        cls.env.company.email = 'office@example.com'
        cls.alice = _make_user(cls.env, 'Alice VM', 'alice_vm@example.com')
        cls.bob = _make_user(cls.env, 'Bob VM', 'bob_vm@example.com')
        cls.carol = _make_user(cls.env, 'Carol VM', 'carol_vm@example.com')
        for user, enabled in ((cls.alice, True), (cls.bob, False)):
            cls.env['connect.user'].with_context(default_client_enabled=False).create({
                'user': user.id, 'voicemail_email_enabled': enabled,
            }) if not user.connect_user else user.connect_user.write(
                {'voicemail_email_enabled': enabled})
        cls.env['connect.settings'].sudo().set_param('recording_storage', 'twilio')
        cls.env['connect.settings'].sudo().set_param('account_sid', ACCOUNT)

    def setUp(self):
        super().setUp()
        client = MagicMock()
        client.recordings.side_effect = lambda sid: SimpleNamespace(fetch=lambda: self._recording(sid))
        self.startPatcher(patch.object(type(self.env['connect.settings']), 'get_client', return_value=client))

    def _recording(self, sid):
        """The recording as Twilio's API returns it, on the call of the last callback."""
        return SimpleNamespace(
            sid=sid, account_sid=ACCOUNT, call_sid=self.recorded_leg, conference_sid=None, source='RecordVerb',
            status='completed', error_code=None, duration='12', start_time=None, price=None, price_unit=None,
            channels=1, encryption_details=None, media_url=URL_A.replace(SID_A, sid))

    def _fixture(self, **extra):
        call = self._create_test_call(
            direction='incoming', status='no-answer',
            called_users=[(6, 0, [self.alice.id, self.bob.id])], **extra)
        channel = self.env['connect.channel'].create({
            'call': call.id,
            'sid': 'CA' + uuid4().hex,
            'caller': '+15551234567', 'called': '+15559876543',
            'status': 'no-answer', 'technical_direction': 'inbound',
        })
        return call, channel

    def _params(self, channel, sid=SID_A, **over):
        self.recorded_leg = channel.sid
        params = {'AccountSid': ACCOUNT, 'CallSid': channel.sid, 'RecordingStatus': 'completed',
                  'RecordingUrl': URL_A.replace(SID_A, sid), 'RecordingDuration': '12', 'RecordingSid': sid}
        params.update(over)
        return params

    def _deliver(self, params):
        with patch.object(type(self.env['bus.bus']), '_sendone') as bus:
            return self.Call.on_vm_recording_status(params), bus

    def test_arrival_files_the_voicemail(self):
        call, channel = self._fixture()
        res, _bus = self._deliver(self._params(channel))
        self.assertTrue(res)
        call.invalidate_recordset()
        self.assertEqual(call.voicemail_stage_id, self.Stage.search([], limit=1))
        self.assertEqual(call.voicemail_assignee_ids, self.alice | self.bob)
        self.assertEqual(call.voicemail_sid, SID_A)
        self.assertEqual(call.status, 'voicemail')
        self.assertEqual(call.call_result, 'voicemail')
        self.assertEqual(call.voicemail_duration, 12)

    def test_existing_stage_and_assignees_are_kept(self):
        stage = self.Stage.search([], offset=2, limit=1) or self.Stage.search([], limit=1)
        call, channel = self._fixture(
            voicemail_stage_id=stage.id,
            voicemail_assignee_ids=[(6, 0, [self.bob.id])])
        self._deliver(self._params(channel))
        call.invalidate_recordset()
        self.assertEqual(call.voicemail_stage_id, stage)
        self.assertEqual(call.voicemail_assignee_ids, self.bob)

    def test_duplicate_recording_sid_is_ignored(self):
        call, channel = self._fixture()
        self._deliver(self._params(channel))
        with patch.object(type(self.env['bus.bus']), '_sendone') as bus, \
                patch(CALL + '._store_voicemail_as_attachment') as store, \
                patch(CALL + '._send_voicemail_email') as mail, \
                patch(CALL + '.write') as write:
            res = self.Call.on_vm_recording_status(self._params(channel))
        self.assertTrue(res)
        bus.assert_not_called()
        store.assert_not_called()
        mail.assert_not_called()
        write.assert_not_called()

    def _deliver_in_order(self, call, params, *reports):
        """Hand in the reports of one recording and return how often its email was asked for."""
        handlers = {'voicemail': self.Call.on_vm_recording_status,
                    'recording': self.env['connect.recording'].on_recording_status}
        with patch.object(type(self.env['bus.bus']), '_sendone'), \
                patch(CALL + '._send_voicemail_email') as mail:
            for report in reports:
                self.assertTrue(handlers[report](params))
        call.invalidate_recordset()
        return mail.call_count

    def _assert_one_voicemail(self, call):
        self.assertEqual(call.voicemail_url, URL_A)
        self.assertEqual(call.voicemail_sid, SID_A)
        self.assertEqual(call.voicemail_duration, 12)
        self.assertEqual(call.status, 'voicemail')
        self.assertTrue(call.voicemail_stage_id)
        recording = self.env['connect.recording'].search([('sid', '=', SID_A)])
        self.assertEqual(len(recording), 1)
        self.assertTrue(recording.twilio_voicemail)
        self.assertEqual(recording.call, call)

    def test_the_general_report_comes_before_the_voicemail_report(self):
        call, channel = self._fixture()
        params = self._params(channel)
        self.assertEqual(self._deliver_in_order(call, params, 'recording'), 0)
        self.assertFalse(call.voicemail_url)
        self.assertEqual(self._deliver_in_order(call, params, 'voicemail', 'voicemail', 'recording'), 1)
        self._assert_one_voicemail(call)

    def test_the_carrier_copy_is_deleted_between_the_general_report_and_the_voicemail_report(self):
        self._store_in_odoo()
        call, channel = self._fixture()
        params = self._params(channel)
        self._deliver_in_order(call, params, 'recording')
        recording = self.env['connect.recording'].search([('sid', '=', SID_A)])
        recording.recording_attachment = base64.b64encode(b'ID3 archived')
        recording.write({'redaction_state': 'none', 'provider_delete_pending': False,
                         'provider_deleted_at': fields.Datetime.now()})
        with patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media') as get, \
                patch(CALL + '._send_voicemail_email') as email, \
                patch.object(self.registry['ir.cron'], '_commit_progress', return_value=float('inf')):
            self._deliver_in_order(call, params, 'voicemail')
            self.Call._cron_store_voicemails()
        get.assert_not_called()
        email.assert_called_once()
        self._assert_one_voicemail(call)
        self.assertEqual(call.voicemail_attachment_id.raw, b'ID3 archived')
        self.assertFalse(call.voicemail_store_pending)

    def test_the_general_report_comes_after_the_voicemail_report(self):
        call, channel = self._fixture()
        self.assertEqual(
            self._deliver_in_order(call, self._params(channel), 'voicemail', 'recording', 'recording'), 1)
        self._assert_one_voicemail(call)

    def test_the_general_report_completes_a_voicemail_that_was_not_ready(self):
        call, channel = self._fixture()
        self.env['connect.settings'].sudo().set_param('twilio_verify_requests', True)
        params = self._params(channel)
        self.assertEqual(self._deliver_in_order(
            call, dict(params, RecordingStatus='absent'), 'voicemail'), 0)
        self.assertEqual(self._deliver_in_order(call, params, 'recording'), 1)
        self._assert_one_voicemail(call)

    def test_a_voicemail_report_does_not_turn_a_call_recording_into_a_voicemail(self):
        call, channel = self._fixture()
        params = self._params(channel)
        self._deliver_in_order(call, params, 'recording')
        recording = self.env['connect.recording'].search([('sid', '=', SID_A)])
        recording.source = 'DialVerb'
        self.assertEqual(self._deliver_in_order(call, params, 'voicemail'), 0)
        self.assertFalse(call.voicemail_url)
        self.assertFalse(recording.twilio_voicemail)

    def test_new_recording_sid_refiles(self):
        call, channel = self._fixture()
        self._deliver(self._params(channel))
        with patch.object(type(self.env['bus.bus']), '_sendone'), \
                patch(CALL + '._send_voicemail_email') as mail:
            self.Call.on_vm_recording_status(self._params(channel, sid=SID_B))
        call.invalidate_recordset()
        self.assertEqual(call.voicemail_sid, SID_B)
        mail.assert_called_once()

    def test_answered_call_keeps_status(self):
        call, channel = self._fixture()
        call.write({'answered_user': self.alice.id})
        call.status = 'completed'
        self._deliver(self._params(channel))
        call.invalidate_recordset()
        self.assertEqual(call.status, 'completed')
        self.assertEqual(call.voicemail_url, URL_A)
        self.assertEqual(call.voicemail_sid, SID_A)

        call2, channel2 = self._fixture()
        call2.status = 'answered'
        self._deliver(self._params(channel2, sid=SID_B))
        call2.invalidate_recordset()
        self.assertEqual(call2.status, 'answered')
        self.assertEqual(call2.voicemail_sid, SID_B)

    def _store_in_odoo(self):
        settings = self.env['connect.settings'].sudo()
        settings.set_param('recording_storage', 'odoo_filestore')
        self.addCleanup(settings.set_param, 'recording_storage', 'twilio')

    def test_the_download_waits_for_the_job(self):
        call, channel = self._fixture()
        self._deliver(self._params(channel))
        self.assertFalse(call.voicemail_store_pending, 'audio kept at the carrier is not downloaded')
        self._store_in_odoo()
        call2, channel2 = self._fixture()
        with patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media') as get:
            self._deliver(self._params(channel2, sid=SID_B))
        get.assert_not_called()
        self.assertTrue(call2.voicemail_store_pending)

    def test_a_failed_download_is_tried_again_and_the_email_goes_once(self):
        self._store_in_odoo()
        call, channel = self._fixture()
        settings_cls = type(self.env['connect.settings'])
        download = 'odoo.addons.connect_pbx.models.call.fetch_trusted_media'
        with patch(CALL + '._send_voicemail_email') as email, \
                patch.object(self.registry['ir.cron'], '_commit_progress', return_value=float('inf')), \
                patch.object(self.env.cr, 'rollback'), \
                patch.object(settings_cls, '_is_trusted_media_url', return_value=True), \
                patch.object(settings_cls, '_get_media_auth', return_value=('u', 'p')):
            self._deliver(self._params(channel))
            email.assert_not_called()
            with patch(download, side_effect=ConnectionError('carrier away')), \
                    self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING'):
                self.Call._cron_store_voicemails()
            self.assertEqual((call.voicemail_store_pending, call.voicemail_store_attempts), (True, 1))
            self.assertGreater(call.voicemail_store_at, fields.Datetime.now())
            email.assert_called_once()
            with patch(download, return_value=(b'ID3', 'audio/mpeg')) as get:
                self.Call._cron_store_voicemails()
                get.assert_not_called()
                call.voicemail_store_at = fields.Datetime.now() - timedelta(seconds=1)
                self.Call._cron_store_voicemails()
                self.Call._cron_store_voicemails()
            get.assert_called_once()
            email.assert_called_once()
        self.assertTrue(call.voicemail_attachment_id)
        self.assertFalse(call.voicemail_store_pending)

    def test_a_download_that_keeps_failing_ends(self):
        call, _channel = self._fixture(voicemail_url=URL_A, voicemail_store_pending=True, voicemail_store_attempts=7)
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'ERROR') as logs:
            call._voicemail_storage_failed(ConnectionError('gone: %s?token=secret' % URL_A))
        self.assertNotIn('secret', '\n'.join(logs.output))
        self.assertFalse(call.voicemail_store_pending)

    def test_bus_notifies_assignees_and_box_members(self):
        box = self.env['connect.voicemail_box'].create({
            'name': 'Arrival Box', 'member_ids': [(6, 0, [self.carol.id])]})
        call, channel = self._fixture(voicemail_box_id=box.id)
        _res, bus = self._deliver(self._params(channel))
        sent = {(c.args[0], c.args[1]) for c in bus.call_args_list}
        for user in (self.alice, self.bob, self.carol):
            self.assertIn(('connect_actions_%s' % user.id, 'voicemail_new'), sent)

    def test_email_only_to_enabled_called_users(self):
        call, channel = self._fixture()
        Template = self.env['mail.template'].__class__
        with patch.object(type(self.env['bus.bus']), '_sendone'), \
                patch.object(Template, 'send_mail', autospec=True) as send:
            self.Call.on_vm_recording_status(self._params(channel))
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs['email_values']['email_to'], self.alice.email)
        self.assertEqual(send.call_args.args[0].env.context.get('voicemail_listen_url'), URL_A)

    def test_no_email_without_a_voicemail(self):
        call = self._create_test_call(direction='incoming', status='no-answer')
        call.called_users = [(4, self.alice.id)]
        with patch.object(type(self.env['mail.template']), 'send_mail') as send:
            call._send_voicemail_email()
        send.assert_not_called()

    def test_side_effect_failures_do_not_break_the_webhook(self):
        self.env['connect.settings'].sudo().set_param('recording_storage', 'odoo_filestore')
        self.addCleanup(self.env['connect.settings'].sudo().set_param,
                        'recording_storage', 'twilio')
        call, channel = self._fixture()
        with patch.object(type(self.env['bus.bus']), '_sendone', side_effect=RuntimeError('bus')), \
                patch(CALL + '._queue_voicemail_storage', side_effect=RuntimeError('store')), \
                patch(CALL + '._send_voicemail_email', side_effect=RuntimeError('mail')):
            res = self.Call.on_vm_recording_status(self._params(channel))
        self.assertTrue(res)
        call.invalidate_recordset()
        self.assertTrue(call.voicemail_stage_id)
        self.assertEqual(call.voicemail_sid, SID_A)

    def test_a_recording_of_an_unknown_call_is_asked_for_again(self):
        for leg in (SimpleNamespace(sid='CA' + uuid4().hex), self.env['connect.channel'].create({
                'sid': 'CA' + uuid4().hex, 'caller': '+15551234567', 'called': '+15559876543',
                'status': 'no-answer', 'technical_direction': 'inbound'})):
            with self.assertRaises(UserError):
                self.Call.on_vm_recording_status(self._params(leg))

    def test_a_later_look_at_the_recording_does_not_announce_it_again(self):
        call, channel = self._fixture()
        self._deliver(self._params(channel))
        with patch(CALL + '._on_voicemail_arrival') as arrival:
            self.env['connect.recording'].sudo().search([('sid', '=', SID_A)]).sync()
        arrival.assert_not_called()
        self.assertEqual(call.voicemail_url, URL_A)

    def test_handler_is_private(self):
        with self.assertRaises(AccessError):
            get_public_method(self.env['connect.call'], 'on_vm_recording_status')

    def test_store_voicemail_as_attachment_base(self):
        call = self._create_test_call(direction='incoming', voicemail_url=URL_A)
        settings_cls = type(self.env['connect.settings'])
        with patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media',
                   return_value=(b'fake', 'audio/mpeg')) as get, \
                patch.object(settings_cls, '_is_trusted_media_url', return_value=True), \
                patch.object(settings_cls, '_get_media_auth', return_value=('u', 'p')):
            call._store_voicemail_as_attachment()
        get.assert_called_once()
        self.assertTrue(call.voicemail_attachment_id)
        self.assertEqual(call.voicemail_attachment_id.res_id, call.id)
        call.voicemail_attachment_id = False
        with patch('odoo.addons.connect_pbx.models.call.fetch_trusted_media') as get, \
                patch.object(settings_cls, '_is_trusted_media_url', return_value=False):
            call._store_voicemail_as_attachment()
        get.assert_not_called()
        self.assertFalse(call.voicemail_attachment_id)


@tagged('post_install', '-at_install')
class TestVoicemailBacklog(ConnectTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Call = cls.env['connect.call']
        cls.user = _make_user(cls.env, 'Dana VM', 'dana_vm@example.com')
        cls.stage = cls.env['connect.voicemail_stage'].search([], limit=1)
        cls.other_stage = cls.env['connect.voicemail_stage'].search([], offset=1, limit=1) or cls.stage
        called = [(6, 0, [cls.user.id])]
        after, before = '2026-11-22 12:00:00', '2026-11-19 12:00:00'
        cls.a = cls._vm(URL_A, called, after)
        cls.b = cls._vm(URL_A.replace(SID_A, SID_B), called, after,
                        voicemail_stage_id=cls.other_stage.id)
        cls.c = cls._vm(URL_A, called, before)
        cls.d = cls._vm('https://api.twilio.com/r/plain.mp3', called, after)
        cls.all = cls.a | cls.b | cls.c | cls.d

    @classmethod
    def _vm(cls, url, called, created, **kw):
        call = cls.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed',
            'caller': '+15551234567', 'called': '+15559876543',
            'voicemail_url': url, 'called_users': called, **kw})
        cls.env.cr.execute(
            'UPDATE connect_call SET create_date=%s WHERE id=%s', (created, call.id))
        call.invalidate_recordset()
        return call

    CUTOFF = '2026-11-20 00:00:00'

    def test_backfill_files_backlog(self):
        n = self.Call._file_voicemail_backlog(self.CUTOFF)
        self.assertEqual(n, 3)
        self.all.invalidate_recordset()
        self.assertEqual(self.a.voicemail_stage_id, self.stage)
        self.assertEqual(self.a.voicemail_assignee_ids, self.user)
        self.assertEqual(self.a.voicemail_sid, SID_A)
        self.assertEqual(self.b.voicemail_stage_id, self.other_stage)
        self.assertEqual(self.b.voicemail_sid, SID_B)
        self.assertFalse(self.c.voicemail_stage_id)
        self.assertFalse(self.c.voicemail_sid)
        self.assertEqual(self.d.voicemail_stage_id, self.stage)
        self.assertFalse(self.d.voicemail_sid)
        for call in self.a | self.b | self.d:
            self.assertEqual(call.status, 'voicemail')
        self.assertEqual(self.c.status, 'completed')

    def test_backfill_leaves_the_box_and_an_answered_call(self):
        connect_user = self.user.connect_user or self.env['connect.user'].with_context(
            default_client_enabled=False).create({'user': self.user.id})
        box = connect_user.voicemail_box_id or self.env['connect.voicemail_box'].create({'name': 'Dana'})
        connect_user.voicemail_box_id = box
        self.a.called_pbx_users = connect_user
        self.b.answered_user = self.user
        self.Call._file_voicemail_backlog(self.CUTOFF)
        self.assertEqual(self.a.status, 'voicemail')
        self.assertFalse(self.a.voicemail_box_id)
        reader = _make_user(self.env, 'Ray VM', 'ray_vm@example.com')
        reader.group_ids = [(4, self.env.ref('connect.group_user').id)]
        self.assertTrue(self.a.with_user(reader).has_access('read'))
        self.assertEqual(self.b.status, 'completed')

    def test_backfill_sends_nothing(self):
        before = self.env['mail.message'].search_count([('model', '=', 'connect.call')])
        with patch.object(type(self.env['bus.bus']), '_sendone') as bus, \
                patch.object(type(self.env['mail.template']), 'send_mail') as send, \
                patch.object(type(self.env['mail.mail']), 'create') as mail_create, \
                patch(CALL + '._store_voicemail_as_attachment') as store, \
                patch(CALL + '._send_voicemail_email') as email:
            self.Call._file_voicemail_backlog(self.CUTOFF)
        for mock in (bus, send, mail_create, store, email):
            mock.assert_not_called()
        after = self.env['mail.message'].search_count([('model', '=', 'connect.call')])
        self.assertEqual(before, after)

    def test_backfill_is_idempotent(self):
        self.Call._file_voicemail_backlog(self.CUTOFF)
        self.all.invalidate_recordset()
        stamps = {c.id: c.write_date for c in self.all}
        self.assertEqual(self.Call._file_voicemail_backlog(self.CUTOFF), 0)
        self.all.invalidate_recordset()
        self.assertEqual({c.id: c.write_date for c in self.all}, stamps)

    def test_the_update_puts_only_the_last_week_in_front_of_staff(self):
        path = os.path.join(get_module_path('connect_pbx'), 'migrations', '19.0.2.1.5', 'end-migrate.py')
        spec = importlib.util.spec_from_file_location('vm_end_migration', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        now = fields.Datetime.now()
        for call, days in ((self.a, 2), (self.b, 20), (self.c, 20), (self.d, 100)):
            self.env.cr.execute('UPDATE connect_call SET create_date=%s WHERE id=%s', (now - timedelta(days=days), call.id))
        self.env.invalidate_all()
        with patch.object(type(self.env['bus.bus']), '_sendone') as bus, \
                patch.object(type(self.env['mail.mail']), 'create') as mail:
            module.migrate(self.env.cr, '19.0.2.1.4')
        bus.assert_not_called()
        mail.assert_not_called()
        self.env.invalidate_all()
        completed = self.env.ref('connect_pbx.voicemail_stage_completed')
        self.assertEqual(self.a.voicemail_stage_id, self.stage)
        self.assertEqual(self.b.voicemail_stage_id, self.other_stage)
        self.assertEqual((self.c.voicemail_stage_id, self.c.voicemail_assignee_ids), (completed, self.user))
        self.assertFalse(self.d.voicemail_stage_id)

    def test_migration_entrypoint(self):
        path = os.path.join(get_module_path('connect_pbx'), 'migrations',
                            '19.0.1.0.11', 'post-migration.py')
        spec = importlib.util.spec_from_file_location('vm_post_migration', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, None)
        self.a.invalidate_recordset()
        self.assertFalse(self.a.voicemail_stage_id)
        module.migrate(self.env.cr, '19.0.1.0.10')
        self.all.invalidate_recordset()
        self.assertEqual(self.a.voicemail_stage_id, self.stage)
        self.assertEqual(self.a.voicemail_sid, SID_A)
        self.assertFalse(self.c.voicemail_stage_id)
