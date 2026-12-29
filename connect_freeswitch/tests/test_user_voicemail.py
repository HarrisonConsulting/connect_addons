# -*- coding: utf-8 -*-
"""FreeSWITCH user voicemail fallback tests."""
import base64
import io
import wave
from unittest.mock import patch

from odoo.tests import new_test_user, tagged
from odoo.tests.common import HttpCase, TransactionCase

from .common import FsTestCommon


@tagged('post_install', '-at_install', 'connect_freeswitch', 'voicemail')
class TestUserVoicemailDialplan(FsTestCommon):

    def _set_webhook_config(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'web.base.url', 'https://odoo.example')
        self.env['connect.settings'].sudo().set_param(
            'freeswitch_webhook_token', 'test-token-test-token-test-token')

    def _create_user_with_exten(self, login, number, **vals):
        user = self._create_connect_user(login, **vals)
        self.env['connect.freeswitch.exten'].create({
            'number': number,
            'model': 'connect.user',
            'res_id': user.id,
        })
        return user

    def test_voicemail_disabled_renders_no_fallback(self):
        self._set_webhook_config()
        user = self._create_user_with_exten(
            'fs_vm_disabled', '9101',
            record_calls=False,
            voicemail_enabled=False,
        )

        xml = user.generate_dialplan({})

        self.assertIn('application="bridge"', xml)
        self.assertNotIn('/freeswitch/webhook/voicemail/', xml)
        self.assertNotIn('tone_stream://', xml)

    def test_voicemail_enabled_renders_prompt_and_recording(self):
        self._set_webhook_config()
        user = self._create_user_with_exten(
            'fs_vm_enabled', '9102',
            record_calls=False,
            voicemail_enabled=True,
            voicemail_prompt='Hello {{ user.name }} & "friends"',
        )
        user.user.name = 'Jane & "QA"'

        xml = user.generate_dialplan({})

        self.assertIn(
            'data="piper|en-US|Hello Jane &amp; &quot;QA&quot; '
            '&amp; &quot;friends&quot;"',
            xml,
        )
        self.assertIn('data="tone_stream://%(1000,0,640)"', xml)
        self.assertIn(
            'application="record" data="https://odoo.example/freeswitch/'
            'webhook/voicemail/test-token-test-token-test-token/'
            '${uuid}.wav 120 200 5"',
            xml,
        )
        self.assertLess(
            xml.index('application="bridge"'),
            xml.index('/freeswitch/webhook/voicemail/'),
        )

    def test_voicemail_prompt_uses_user_language(self):
        self._set_webhook_config()
        user = self._create_user_with_exten(
            'fs_vm_lang', '9103',
            record_calls=False,
            voicemail_enabled=True,
            voicemail_prompt='Bonjour',
            language='fr-FR',
        )

        xml = user.generate_dialplan({})

        self.assertIn('data="piper|fr-FR|Bonjour"', xml)


@tagged('post_install', '-at_install', 'connect_freeswitch', 'voicemail')
class TestVoicemailWebhook(HttpCase):

    def _token(self):
        token = 'test-token-test-token-test-token'
        self.env['connect.settings'].sudo().set_param(
            'freeswitch_webhook_token', token)
        return token

    def test_voicemail_rejects_wrong_path_token(self):
        resp = self.opener.put(
            self.base_url()
            + '/freeswitch/webhook/voicemail/wrong/u1.wav',
            data=b'RIFFxxxx')
        self.assertEqual(resp.status_code, 401)

    def test_voicemail_accepts_path_token(self):
        resp = self.opener.put(
            self.base_url()
            + '/freeswitch/webhook/voicemail/%s/u1.wav' % self._token(),
            data=b'')
        self.assertEqual(resp.status_code, 400)

    def test_voicemail_upload_creates_recording(self):
        uuid = 'vm-upload-1'
        resp = self.opener.put(
            self.base_url()
            + '/freeswitch/webhook/voicemail/%s/%s.wav'
            % (self._token(), uuid),
            data=b'RIFFxxxx')

        self.assertEqual(resp.status_code, 200)
        recording = self.env['connect.recording'].sudo().search([
            ('call_sid', '=', uuid),
            ('source', '=', 'freeswitch_voicemail'),
        ], limit=1)
        self.assertTrue(recording)
        self.assertEqual(recording.recording_filename, '%s.wav' % uuid)
        self.assertTrue(recording.recording_attachment)

    def test_voicemail_upload_updates_existing_call(self):
        uuid = 'vm-existing-call-1'
        call = self.env['connect.call'].with_context(
            tracking_disable=True).create({
                'caller': '+15550001111',
                'called': '9102',
                'status': 'no-answer',
                'direction': 'incoming',
            })
        self.env['connect.channel'].with_context(tracking_disable=True).create({
            'sid': uuid,
            'call': call.id,
            'caller': '+15550001111',
            'called': '9102',
            'status': 'no-answer',
            'technical_direction': 'inbound',
            'duration': 12,
        })

        url = self.base_url() + '/freeswitch/webhook/voicemail/%s/%s.wav' % (self._token(), uuid)
        with patch.object(type(call), '_on_voicemail_arrival') as arrival:
            for _delivery in range(2):
                self.assertEqual(self.opener.put(url, data=b'RIFFxxxx').status_code, 200)
        arrival.assert_called_once()
        call.invalidate_recordset(['voicemail_url', 'voicemail_recording_id', 'voicemail_duration'])
        recording = call.voicemail_recording_id
        self.assertTrue(recording)
        self.assertEqual(call.voicemail_url, '/connect/recording/%d' % recording.id)
        self.assertEqual(call.voicemail_duration, 12)
        self.assertIn('fa-envelope-o', call.voicemail_icon)
        self.assertIn('/connect/voicemail/%d' % call.id, call.voicemail_widget)

    def _leave(self, uuid, user, sample, **values):
        """One voicemail for `user` through the upload FreeSWITCH makes, a second of `sample`."""
        audio = io.BytesIO()
        with wave.open(audio, 'wb') as writer:
            writer.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            writer.writeframes(sample * 8000)
        call = self.env['connect.call'].create({
            'caller': '+15550001111', 'called': '9102', 'status': 'no-answer', 'direction': 'incoming',
            'called_users': [(6, 0, user.ids)], **values})
        self.env['connect.channel'].create({
            'sid': uuid, 'call': call.id, 'caller': '+15550001111', 'called': '9102',
            'status': 'no-answer', 'technical_direction': 'inbound'})
        with patch.object(type(self.env['mail.template']), 'send_mail', return_value=False) as send, \
                patch.object(type(self.env['bus.bus']), '_sendone', autospec=True) as bus:
            reply = self.opener.put(self.base_url() + '/freeswitch/webhook/voicemail/%s/%s.wav' % (
                self._token(), uuid), data=audio.getvalue())
        self.assertEqual(reply.status_code, 200)
        call.invalidate_recordset()
        self.assertTrue(call.voicemail_url)
        self.told = {item.args[1] for item in bus.call_args_list if item.args[2] == 'voicemail_new'}
        return call, send

    def test_a_voicemail_is_filed_and_announced_only_when_asked(self):
        if 'connect.voicemail_box' not in self.env:
            self.skipTest('Requires Connect PBX')
        user = new_test_user(self.env, login='fs-voicemail', email='fs-voicemail@example.com',
                             groups='base.group_user,connect.group_user')
        agent = self.env['connect.user'].with_context(no_twilio_create=True).create({'user': user.id})
        self.assertTrue(agent.voicemail_email_enabled)
        companies = self.env['res.company'].search([])
        companies.email = 'office@example.com'
        settings = self.env['connect.settings'].sudo()
        self.assertFalse(settings.get_param('freeswitch_voicemail_announce'))
        loud, quiet = b'\x00\x20', b'\x00\x00'
        member, stranger = (new_test_user(self.env, login=login, groups='base.group_user,connect.group_user')
                            for login in ('fs-member', 'fs-stranger'))
        box = {'voicemail_box_id': self.env['connect.voicemail_box'].create(
            {'name': 'Main line', 'member_ids': [(6, 0, member.ids)]}).id}
        call, send = self._leave('vm-off', user, loud, **box)
        send.assert_not_called()
        self.assertFalse(self.told)
        self.assertTrue(call.voicemail_stage_id)
        self.assertEqual((call.voicemail_assignee_ids, call.status), (user, 'voicemail'))
        self.assertFalse(self.env['mail.notification'].search([('res_partner_id', '=', user.partner_id.id)]))
        settings.set_param('freeswitch_voicemail_announce', True)
        call, send = self._leave('vm-on', user, loud, **box)
        self.assertEqual(self.told, {'connect_actions_%d' % person.id for person in (user, member)})
        self.assertEqual(send.call_count, 1)
        self.assertFalse(send.call_args.kwargs['force_send'])
        self.assertEqual(send.call_args.kwargs['email_values'], {
            'email_to': user.email, 'email_from': 'office@example.com'})
        call, send = self._leave('vm-silent', user, quiet, **box)
        send.assert_not_called()
        self.assertFalse(self.told)
        self.assertTrue(call.voicemail_stage_id)
        companies.email = False
        with self.assertLogs('odoo.addons.connect_pbx.models.call', 'WARNING') as logs:
            call, send = self._leave('vm-no-sender', user, loud)
        send.assert_not_called()
        self.assertIn('no email address to send from', logs.output[0])

    def test_a_voicemail_for_a_person_keeps_its_status_in_either_order(self):
        user = new_test_user(self.env, login='fs-person', groups='base.group_user,connect.group_user')
        agent = self.env['connect.user'].with_context(no_twilio_create=True).create({'user': user.id})
        for sound_first in (True, False):
            uuid = 'vm-person-%d' % sound_first

            def report():
                self.env['connect.call']._process_cdr_locked({
                    'uuid': uuid, 'caller': '+15550001111', 'called': '9102', 'direction': 'inbound',
                    'odoo_call_direction': 'inbound', 'hangup_cause': 'NORMAL_CLEARING', 'duration': 9,
                    'called_pbx_user_id': agent.id})

            def upload():
                self.opener.put(self.base_url() + '/freeswitch/webhook/voicemail/%s/%s.wav' % (
                    self._token(), uuid), data=b'RIFFxxxx')
            for step in ((upload, report, report) if sound_first else (report, upload, report)):
                step()
            self.env.invalidate_all()
            with self.subTest(sound_first=sound_first):
                call = self.env['connect.channel'].search([('sid', '=', uuid)]).call
                self.assertTrue(call.voicemail_url)
                self.assertEqual(call.status, 'voicemail')


@tagged('post_install', '-at_install', 'connect_freeswitch', 'voicemail')
class TestVoicemailCdrLink(TransactionCase):

    def test_orphan_voicemail_upload_links_to_call_on_cdr(self):
        uuid = 'vm-orphan-cdr-1'
        recording = self.env['connect.recording'].sudo().create({
            'call_sid': uuid,
            'status': 'completed',
            'source': 'freeswitch_voicemail',
            'recording_attachment': base64.b64encode(b'RIFFxxxx'),
            'recording_filename': '%s.wav' % uuid,
        })
        cdr_data = {
            'uuid': uuid,
            'caller': '+15550001111',
            'called': '9103',
            'direction': 'inbound',
            'hangup_cause': 'NO_ANSWER',
            'duration': 9,
            'odoo_call_direction': 'inbound',
        }

        with patch.object(
            type(self.env['connect.settings']),
            'connect_reload_view',
        ):
            call_id = self.env['connect.call']._process_cdr_locked(cdr_data)

        call = self.env['connect.call'].browse(call_id)
        recording.invalidate_recordset(['call', 'channel'])
        self.assertEqual(recording.call, call)
        self.assertTrue(recording.channel)
        self.assertEqual(call.voicemail_recording_id, recording)
        self.assertEqual(call.voicemail_url, '/connect/recording/%d' % recording.id)
        self.assertEqual(call.voicemail_duration, 9)
