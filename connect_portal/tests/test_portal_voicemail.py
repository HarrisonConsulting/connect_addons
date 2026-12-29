# -*- coding: utf-8 -*-
"""connect_portal voicemail tests.

Covers the security-critical surface: member-box scoping of the voicemail
list/update, and the membership-authorized audio serve route (200 member /
403 non-member / 404 missing). The serve route is the new trust boundary —
audio is gated by box membership, not the internal telephony group.
"""

import base64
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, tagged

_RAW_AUDIO = b'RIFF\x00\x00\x00\x00WAVEfakebytes'


class PortalVoicemailCommon:
    """Shared fixture: two portal agents, each with a member box + a voicemail."""

    @classmethod
    def _setup_voicemail_fixture(cls):
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({'friendly_name': 'VM Domain', 'subdomain': 'vmdom'})
        cls.user_a = cls._make_portal_agent('VM Agent A', 'vma@example.com', 'vmagenta')
        cls.user_b = cls._make_portal_agent('VM Agent B', 'vmb@example.com', 'vmagentb')
        cls.box_a = cls.env['connect.user'].search(
            [('user', '=', cls.user_a.id)], limit=1).voicemail_box_id
        cls.box_b = cls.env['connect.user'].search(
            [('user', '=', cls.user_b.id)], limit=1).voicemail_box_id
        cls.vm_a = cls._make_voicemail(cls.box_a, 'Hello from A')
        cls.vm_b = cls._make_voicemail(cls.box_b, 'Hello from B')

    @classmethod
    def _make_portal_agent(cls, name, login, username):
        user = cls.env['res.users'].create({
            'name': name,
            'login': login,
            'password': login,  # HttpCase authenticate needs a password
            'group_ids': [Command.link(cls.env.ref('base.group_portal').id)],
        })
        cuser = cls.env['connect.user'].with_context(no_twilio_create=True).create({
            'username': username,
            'domain': cls.domain.id,
            'user': user.id,
            'voicemail_box_id': cls.env['connect.voicemail_box'].create({
                'name': name, 'member_ids': [Command.link(user.id)]}).id,
        })
        cls.env['connect.agent'].create(
            {'connect_user_id': cuser.id, 'is_portal': True})
        return user

    @classmethod
    def _make_voicemail(cls, box, transcript):
        # call_result is computed: voicemail_url drives it to 'voicemail'
        # (call.py _compute_analytics_fields). The serve route still prefers
        # the local attachment, so no network fetch happens in tests.
        call = cls.env['connect.call'].create({
            'voicemail_url': 'https://example.invalid/rec.wav',
            'voicemail_box_id': box.id,
            'voicemail_duration': 12,
            'caller': '+15551234567',
            'voicemail_transcript': transcript,
        })
        call.voicemail_attachment_id = cls.env['ir.attachment'].create({
            'name': f'{box.name}_vm.wav',
            'datas': base64.b64encode(_RAW_AUDIO).decode(),
            'mimetype': 'audio/wav',
            'res_model': 'connect.call',
            'res_id': call.id,
        })
        return call


@tagged('post_install', '-at_install')
class TestPortalVoicemailModel(PortalVoicemailCommon, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_voicemail_fixture()

    def test_list_scoped_to_member_boxes(self):
        Call = self.env['connect.call'].with_user(self.user_a)
        rows = Call._portal_scoped_search([('call_result', '=', 'voicemail')])
        self.assertIn(self.vm_a, rows)
        self.assertNotIn(self.vm_b, rows, 'agent A must not see B\'s box voicemails')

    def test_update_self_assign_and_stage_in_scope(self):
        Call = self.env['connect.call'].with_user(self.user_a)
        call = Call._portal_scoped_get(self.vm_a.id)
        self.assertTrue(call)
        stage = self.env.ref('connect_pbx.voicemail_stage_working')
        call.write({
            'voicemail_stage_id': stage.id,
            'voicemail_assignee_ids': [Command.link(self.user_a.id)],
        })
        self.assertEqual(self.vm_a.voicemail_stage_id, stage)
        self.assertIn(self.user_a, self.vm_a.voicemail_assignee_ids)

    def test_update_out_of_scope_blocked(self):
        Call = self.env['connect.call'].with_user(self.user_a)
        self.assertFalse(Call._portal_scoped_get(self.vm_b.id),
                         'agent A cannot reach B\'s voicemail for update')

    # -- Negative ACL coverage -----------
    def test_no_direct_call_write_access(self):
        """connect.call write is not granted to the portal group — the only
        write path is the sudo update controller (closes the voicemail_url
        credential-exfil vector)."""
        Call = self.env['connect.call'].with_user(self.user_a)
        self.assertTrue(Call.has_access('read'))
        self.assertFalse(Call.has_access('write'))

    def test_no_connect_user_read_access(self):
        """connect.user is not RPC-reachable by a portal agent (closes the
        get_all_presence enumeration vector); the softphone token comes from
        the gated route instead."""
        self.assertFalse(
            self.env['connect.user'].with_user(self.user_a).has_access('read'))

    def test_no_direct_agent_write_access(self):
        Agent = self.env['connect.agent'].with_user(self.user_a)
        self.assertTrue(Agent.has_access('read'))
        self.assertFalse(Agent.has_access('write'))

    def test_task_and_reservation_isolation(self):
        """Self-scoped record rules keep agent A out of agent B's tasks and
        reservations."""
        agent_b = self.env['connect.agent'].search(
            [('user_id', '=', self.user_b.id)], limit=1)
        queue = self.env['connect.queue'].create({'name': 'Isolation Queue'})
        task = self.env['connect.task'].create({
            'queue_id': queue.id,
            'assigned_agent_id': agent_b.id,
        })
        resv = self.env['connect.task.reservation'].create({
            'task_id': task.id,
            'agent_id': agent_b.id,
            'timeout_at': fields.Datetime.now(),
        })
        Task = self.env['connect.task'].with_user(self.user_a)
        self.assertNotIn(task, Task.search([]))
        with self.assertRaises(AccessError):
            task.with_user(self.user_a).read(['state'])
        Resv = self.env['connect.task.reservation'].with_user(self.user_a)
        self.assertNotIn(resv, Resv.search([]))


@tagged('post_install', '-at_install')
class TestPortalVoicemailRoutes(PortalVoicemailCommon, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_voicemail_fixture()

    def test_serve_audio_member_200(self):
        self.authenticate('vma@example.com', 'vma@example.com')
        resp = self.url_open(f'/connect-portal/voicemail/audio/{self.vm_a.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, _RAW_AUDIO)

    def test_serve_audio_non_member_404(self):
        """Out-of-scope is indistinguishable from missing (fail closed, no
        id-existence oracle)."""
        self.authenticate('vmb@example.com', 'vmb@example.com')
        resp = self.url_open(f'/connect-portal/voicemail/audio/{self.vm_a.id}')
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(_RAW_AUDIO, resp.content)

    def test_serve_audio_missing_404(self):
        self.authenticate('vma@example.com', 'vma@example.com')
        resp = self.url_open('/connect-portal/voicemail/audio/9999999')
        self.assertEqual(resp.status_code, 404)

    def test_serve_audio_from_the_recording_that_holds_it(self):
        vm = self.env['connect.call'].create({
            'voicemail_box_id': self.env['connect.voicemail_box'].create({
                'name': 'Recording box', 'member_ids': [Command.link(self.user_a.id)]}).id,
            'caller': '+15550000000',
        })
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create({
            'recording_attachment': base64.b64encode(_RAW_AUDIO), 'recording_filename': 'vm.wav',
            'call': vm.id})
        vm.write({
            'voicemail_url': '/connect/recording/%d' % recording.id,
            'voicemail_recording_id': recording.id,
        })
        with patch('odoo.addons.connect_portal.controllers.voicemail.requests.get') as get:
            self.authenticate('vma@example.com', 'vma@example.com')
            resp = self.url_open(f'/connect-portal/voicemail/audio/{vm.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, _RAW_AUDIO)
        get.assert_not_called()

    def test_serve_audio_from_the_recording_when_the_carrier_copy_is_gone(self):
        vm = self._voicemail_at('https://api.twilio.com/rec/gone.wav')
        vm.voicemail_box_id = self.env['connect.voicemail_box'].create({
            'name': 'Archived box', 'member_ids': [Command.link(self.user_a.id)]})
        self.env['connect.recording'].with_context(skip_transcription=True).create({
            'recording_attachment': base64.b64encode(_RAW_AUDIO), 'media_url': vm.voicemail_url,
            'provider_deleted_at': fields.Datetime.now(), 'call': vm.id})
        with patch('odoo.addons.connect_portal.controllers.voicemail.requests.get') as get:
            self.authenticate('vma@example.com', 'vma@example.com')
            resp = self.url_open(f'/connect-portal/voicemail/audio/{vm.id}')
            self.authenticate('vmb@example.com', 'vmb@example.com')
            outsider = self.url_open(f'/connect-portal/voicemail/audio/{vm.id}')
        self.assertEqual((resp.status_code, resp.content), (200, _RAW_AUDIO))
        self.assertEqual(outsider.status_code, 404)
        self.assertNotIn(_RAW_AUDIO, outsider.content)
        get.assert_not_called()

    def test_voicemail_page_renders_for_agent(self):
        self.authenticate('vma@example.com', 'vma@example.com')
        resp = self.url_open('/connect-portal/voicemail')
        self.assertEqual(resp.status_code, 200)

    def test_serve_audio_rejects_untrusted_host(self):
        """A voicemail whose URL points off the Twilio media hosts is refused
        before any credential is attached."""
        bad = self.env['connect.call'].create({
            'voicemail_url': 'https://evil.example/steal.wav',
            'voicemail_box_id': self.box_a.id,
            'voicemail_duration': 3,
            'caller': '+15550000000',
        })
        self.authenticate('vma@example.com', 'vma@example.com')
        resp = self.url_open(f'/connect-portal/voicemail/audio/{bad.id}')
        self.assertEqual(resp.status_code, 404)

    def _voicemail_at(self, url):
        return self.env['connect.call'].create({
            'voicemail_url': url,
            'voicemail_box_id': self.box_a.id,
            'voicemail_duration': 3,
            'caller': '+15550000000',
        })

    def _as_compatible_provider(self):
        """Simulate a second installed provider module: _get_media_auth()
        hands back credentials only for the host it owns, exactly like
        connect_twilio's own override does for twilio.com."""
        Settings = type(self.env['connect.settings'])

        def _fake_get_media_auth(_self, media_url):
            host = (urlparse(media_url or '').hostname or '').lower()
            if host == 'voiceml.voicetel.com':
                return ('ACvoicetel', 'voicetel-key')
            return None

        return patch.object(Settings, '_get_media_auth', _fake_get_media_auth)

    def test_serve_audio_from_compatible_provider_host(self):
        """Under a compatible provider the proxy fetches from its own host
        with its own credentials, not Twilio's."""
        vm = self._voicemail_at('https://voiceml.voicetel.com/rec/1.wav')
        fetched = MagicMock(status_code=200, content=_RAW_AUDIO)
        with self._as_compatible_provider(), patch(
                'odoo.addons.connect_portal.controllers.voicemail.requests.get',
                return_value=fetched) as get:
            self.authenticate('vma@example.com', 'vma@example.com')
            resp = self.url_open(f'/connect-portal/voicemail/audio/{vm.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, _RAW_AUDIO)
        self.assertEqual(get.call_args.kwargs['auth'], ('ACvoicetel', 'voicetel-key'))

    def test_compatible_provider_credentials_never_sent_to_twilio(self):
        vm = self._voicemail_at('https://api.twilio.com/rec/1.wav')
        with self._as_compatible_provider(), patch(
                'odoo.addons.connect_portal.controllers.voicemail.requests.get') as get:
            self.authenticate('vma@example.com', 'vma@example.com')
            resp = self.url_open(f'/connect-portal/voicemail/audio/{vm.id}')
        self.assertEqual(resp.status_code, 404)
        get.assert_not_called()

    def test_non_agent_refused_at_route(self):
        """A portal user without a connect.agent is refused by the gate."""
        plain = self.env['res.users'].create({
            'name': 'Plain Portal',
            'login': 'plainportal@example.com',
            'password': 'plainportal@example.com',
            'group_ids': [Command.link(self.env.ref('base.group_portal').id)],
        })
        self.env.flush_all()
        self.authenticate('plainportal@example.com', 'plainportal@example.com')
        page = self.url_open('/connect-portal/console')
        self.assertEqual(page.status_code, 403)
        audio = self.url_open(f'/connect-portal/voicemail/audio/{self.vm_a.id}')
        self.assertEqual(audio.status_code, 403)
