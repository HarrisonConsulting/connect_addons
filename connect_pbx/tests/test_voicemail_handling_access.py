# -*- coding: utf-8 -*-
"""Plain Connect users handle the voicemails they can already read."""

from tempfile import NamedTemporaryFile
from unittest.mock import MagicMock, patch

from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common import ConnectTestCase

from ..models.call import Call as PbxCall


@tagged('post_install', '-at_install')
class TestVoicemailHandlingAccess(ConnectTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        group = cls.env.ref('connect.group_user')
        internal = cls.env.ref('base.group_user')
        Users = cls.env['res.users']
        cls.alice = Users.create({
            'name': 'Alice Handling', 'login': 'alice_handling@example.com',
            'email': 'alice_handling@example.com', 'group_ids': [(4, internal.id), (4, group.id)],
        })
        cls.bob = Users.create({
            'name': 'Bob Handling', 'login': 'bob_handling@example.com',
            'email': 'bob_handling@example.com', 'group_ids': [(4, internal.id), (4, group.id)],
        })
        for user in (cls.alice, cls.bob):
            assert not user.has_group('connect.group_admin'), 'test users must be plain'
        cls.sales_box = cls.env['connect.voicemail_box'].create({
            'name': 'Sales Handling Box', 'member_ids': [(6, 0, [cls.alice.id])],
        })
        cls.working = cls.env.ref('connect_pbx.voicemail_stage_working')

    def _voicemail(self, **kw):
        return self._create_test_call(
            direction='incoming', status='voicemail',
            voicemail_url='https://media.example.com/r/handling.mp3', **kw)

    def test_member_assigns_box_voicemail_to_self(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        vm.with_user(self.alice).action_assign_to_me()
        self.assertIn(self.alice, vm.voicemail_assignee_ids)

    def test_anyone_assigns_unboxed_voicemail(self):
        vm = self._voicemail()
        vm.with_user(self.bob).action_assign_to_me()
        self.assertIn(self.bob, vm.voicemail_assignee_ids)

    def test_member_moves_stage_like_the_kanban(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        vm.with_user(self.alice).web_save({'voicemail_stage_id': self.working.id}, {})
        self.assertEqual(vm.voicemail_stage_id, self.working)

    def test_member_unassigns_and_writes_notes(self):
        vm = self._voicemail(
            voicemail_box_id=self.sales_box.id,
            voicemail_assignee_ids=[(6, 0, [self.alice.id, self.bob.id])])
        vm.with_user(self.alice).write({
            'voicemail_assignee_ids': [Command.unlink(self.alice.id)],
            'summary': '<p>Called back</p>',
        })
        self.assertNotIn(self.alice, vm.voicemail_assignee_ids)
        self.assertIn(self.bob, vm.voicemail_assignee_ids)
        self.assertIn('Called back', vm.summary)

    def test_member_cannot_update_assignee_user_record(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({
                'voicemail_assignee_ids': [Command.update(self.bob.id, {'name': 'Renamed'})]})
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({
                'voicemail_assignee_ids': [Command.create({'name': 'X', 'login': 'x_handling@example.com'})]})
        self.assertEqual(self.bob.name, 'Bob Handling')
        self.assertFalse(vm.voicemail_assignee_ids)

    def test_member_cannot_link_share_or_inactive_user(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        portal = self.env['res.users'].create({
            'name': 'Portal Handling', 'login': 'portal_handling@example.com',
            'group_ids': [(6, 0, [self.env.ref('base.group_portal').id])],
        })
        self.assertTrue(portal.share)
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({'voicemail_assignee_ids': [Command.link(portal.id)]})
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({'voicemail_assignee_ids': [Command.set([self.alice.id, portal.id])]})
        self.bob.active = False
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({'voicemail_assignee_ids': [Command.link(self.bob.id)]})
        self.assertFalse(vm.voicemail_assignee_ids)

    def test_member_set_and_clear_assignees(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        vm.with_user(self.alice).write({'voicemail_assignee_ids': [Command.set([self.alice.id, self.bob.id])]})
        self.assertEqual(vm.voicemail_assignee_ids, self.alice | self.bob)
        vm.with_user(self.alice).write({'voicemail_assignee_ids': [Command.clear()]})
        self.assertFalse(vm.voicemail_assignee_ids)

    def test_member_stage_change_is_authored_by_member(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        self.env.cr.precommit.run()  # settle the create's pending tracking first
        vm_alice = vm.with_user(self.alice).with_context(tracking_disable=False, mail_notrack=False)
        vm_alice.write({'voicemail_stage_id': self.working.id})
        self.env.cr.precommit.run()  # tracking is finalised before commit
        vm.invalidate_recordset()
        tracked = vm.sudo().message_ids.filtered('tracking_value_ids')
        self.assertTrue(tracked, 'stage change was not tracked')
        self.assertEqual(tracked.author_id, self.alice.partner_id)

    def test_non_member_is_refused(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        with self.assertRaises(AccessError):
            vm.with_user(self.bob).action_assign_to_me()
        with self.assertRaises(AccessError):
            vm.with_user(self.bob).write({'voicemail_stage_id': self.working.id})
        vm.invalidate_recordset()
        self.assertFalse(vm.voicemail_assignee_ids)
        self.assertNotEqual(vm.voicemail_stage_id, self.working)

    def test_member_cannot_write_other_fields(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({'caller': '+15550000001'})
        with self.assertRaises(AccessError):
            vm.with_user(self.alice).write({
                'voicemail_stage_id': self.working.id, 'caller': '+15550000001'})

    def test_box_call_without_voicemail_is_not_handled(self):
        call = self._create_test_call(status='completed', voicemail_box_id=self.sales_box.id)
        with self.assertRaises(AccessError):
            call.with_user(self.alice).write({'voicemail_stage_id': self.working.id})

    def test_own_call_still_fully_writable(self):
        call = self._voicemail(called_users=[(6, 0, [self.alice.id])])
        call.with_user(self.alice).write({'caller': '+15550000002'})
        self.assertEqual(call.caller, '+15550000002')

    def test_read_scope_unchanged(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        with self.assertRaises(AccessError):
            vm.with_user(self.bob).read(['voicemail_url'])

    def test_only_who_handles_a_voicemail_may_ask_for_its_text(self):
        vm = self._voicemail(voicemail_box_id=self.sales_box.id)
        with patch.object(type(vm), '_queue_voicemail_transcription') as queue:
            with self.assertRaises(AccessError):
                vm.with_user(self.bob).action_transcribe()
            queue.assert_not_called()
            vm.with_user(self.alice).action_transcribe()
            queue.assert_called_once()

    def test_the_job_writes_a_requested_voicemail_once(self):
        client = MagicMock()
        client.audio.transcriptions.create.return_value = 'call me back'
        vm, broken = self._voicemail(), self._voicemail()
        (vm | broken).write({'voicemail_transcription_requested': True})
        broken.voicemail_transcript = False

        def audio(call):
            if call == broken:
                raise ValidationError('no audio')
            with NamedTemporaryFile(delete=False, suffix='.wav') as file:
                file.write(b'RIFF')
            return file.name

        with patch.object(type(self.env['connect.settings']), 'get_openai_client', return_value=client), \
                patch.object(self.registry['ir.cron'], '_commit_progress', return_value=float('inf')), \
                patch.object(type(vm), '_download_voicemail_audio', audio), \
                mute_logger('odoo.addons.connect.models.recording'):
            for _run in range(2):
                # The transcription add-on writes requested voicemails in jobs of its own.
                PbxCall._transcribe_requested_voicemails(self.env['connect.call'])
        client.audio.transcriptions.create.assert_called_once()
        self.assertEqual(vm.voicemail_transcript, 'call me back')
        self.assertFalse(vm.voicemail_transcription_requested or broken.voicemail_transcription_requested)
        self.assertIn('no audio', broken.message_ids[0].body)
