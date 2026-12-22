"""Move calls out: one row's order changes, the stored selections are read back, and the same press undoes it.

The fake phone service is never asked anything: nothing here places a call.
"""
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from ..tools import words
from ..tools.policy import digest
from ..wizard.person_onboarding import STARTED_OVER
from .fixtures import browser_seat, make_endpoint
from .test_line_assignment import LineCase

SIP = 'agent5073@sip.connect.invalid'
OTHER_SIP = 'agent5074@sip.connect.invalid'
LISTED = '+12025550199'
LOG = 'Calls out changed from 1. Desk, 2. Plan line to 1. Plan line, 2. Desk.'


@tagged('post_install', '-at_install')
class TestOutboundSwitch(LineCase):
    def setUp(self):
        super().setUp()
        self.Switch = self.env['connect.apidaze.outbound.switch'].with_user(self.admin)
        self.desk = self.env['connect.tool'].create({'name': 'Desk', 'adapter': 'sip'})
        self.person_user = self.connect_user()
        self.desk_row = self.env['connect.user.tool'].create(
            {'user_id': self.person_user.id, 'tool_id': self.desk.id, 'use': 'both', 'sequence': 10})
        self.plan_row = self.env['connect.user.tool'].create(
            {'user_id': self.person_user.id, 'tool_id': self.tool.id, 'use': 'voice', 'sequence': 20})
        self.seat = make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'sipaccount',
            'identity': SIP, 'caller_id': LISTED, 'approved': True})
        self.calling_on()

    def calling_on(self):
        self.config.write({'enabled': True, 'callback_hash': digest('t' * 43),
                           'script_readback_hash': digest('t' * 43)})
        with patch.object(type(self.config), '_check_account', lambda config: ('ok', words.ACCOUNT_WORDS['ok'])):
            self.config._turn_on_dialing()

    def screen(self, target=None, tick=True, admin=None):
        Switch = self.Switch.with_user(admin) if admin else self.Switch
        action = Switch._open_for(self.config, self.person, target)
        screen = Switch.browse(action['res_id'])
        if tick:
            screen.write({'confirm_switch': True})
        return screen

    def order(self):
        self.person_user.invalidate_recordset()
        return [row.tool_id for row in self.person_user.ordered_tools('voice')]

    def selections(self):
        self.person_user.invalidate_recordset()
        return (self.person_user.originate_provider, self.person_user.message_provider,
                self.person_user.first_tool('message'))

    def refuses(self, screen, sentence):
        before = (self.order(), [(row.tool_id.id, row.sequence, row.role, row.use)
                                 for row in self.person_user.tool_assignment_ids.sorted('id')])
        with self.assertRaises(UserError) as caught:
            screen.action_switch()
        self.assertEqual(caught.exception.args[0], sentence)
        self.person_user.invalidate_recordset()
        self.assertEqual(before, (self.order(), [(row.tool_id.id, row.sequence, row.role, row.use)
                                                 for row in self.person_user.tool_assignment_ids.sorted('id')]))
        self.assertEqual(self.fake.unexpected, [])

    def test_the_orders_are_shown_before_and_after(self):
        screen = self.screen(tick=False)
        self.assertEqual((screen.before_order, screen.after_order), ('1. Desk, 2. Plan line', '1. Plan line, 2. Desk'))
        self.assertEqual(screen.preview, words.SWITCH_PREVIEW % {
            'before': '1. Desk, 2. Plan line', 'after': '1. Plan line, 2. Desk'})
        self.assertEqual(screen.target_tool_id, self.tool)

    def test_the_plan_goes_first_for_calls_and_texts_stay(self):
        before = self.selections()
        self.assertEqual(before[0], False)
        screen = self.screen()
        screen.action_switch()
        self.assertEqual(self.order(), [self.tool, self.desk])
        after = self.selections()
        self.assertEqual(after[0], 'apidaze')
        self.assertEqual(after[1:], before[1:])
        self.assertEqual(after[2], self.desk, 'Their texts still go through the row that is both.')
        self.assertEqual(screen.result, words.SWITCH_DONE % {'first': 'Plan line'})
        self.assertEqual(self.fake.unexpected, [])
        self.assertFalse(self.fake.sent('POST'), 'No call was placed.')

    def test_a_both_row_on_another_service_keeps_its_texts(self):
        self.needs_twilio()
        self.desk_row.write({'tool_id': self.twilio.id})
        before = self.selections()
        self.assertEqual(before[:2], ('twilio', 'twilio'))
        self.screen().action_switch()
        after = self.selections()
        self.assertEqual((after[0], after[1], after[2]), ('apidaze', 'twilio', self.twilio))

    def test_the_change_is_noted_on_their_contact_as_an_internal_note(self):
        self.screen().action_switch()
        notes = self.person.partner_id.message_ids.filtered(lambda message: LOG in str(message.body))
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes.subtype_id, self.env.ref('mail.mt_note'))

    def test_a_line_that_is_already_first_writes_nothing(self):
        screen = self.screen(target=self.desk)
        sequences = self.plan_row.sequence, self.desk_row.sequence
        screen.action_switch()
        self.assertEqual((self.plan_row.sequence, self.desk_row.sequence), sequences)
        self.assertFalse(self.person.partner_id.message_ids.filtered(lambda message: 'Calls out changed' in str(message.body)))

    def test_the_connect_user_is_not_a_thread(self):
        self.assertNotIn('message_ids', self.env['connect.user']._fields)

    def test_the_same_press_puts_the_first_line_back(self):
        screen = self.screen()
        done = screen.action_switch()
        self.assertEqual(done['context']['put_back_tool_id'], self.desk.id)
        back = screen.with_context(done['context']).action_put_back()
        undo = self.Switch.browse(back['res_id'])
        self.assertEqual(undo.target_tool_id, self.desk)
        undo.write({'confirm_switch': True})
        undo.action_switch()
        self.assertEqual(self.order(), [self.desk, self.tool])
        self.assertEqual(self.selections()[0], False)

    def test_putting_back_a_line_that_is_not_theirs_refuses(self):
        screen = self.screen()
        screen.action_switch()
        other = self.env['connect.tool'].create({'name': 'Other', 'adapter': 'sip'})
        with self.assertRaises(UserError):
            screen.with_context(put_back_tool_id=other.id).action_put_back()

    def test_a_person_who_answers_only_in_the_browser_is_refused(self):
        self.seat.write({'approved': False})
        browser_seat(self.config, self.person, LISTED)
        self.refuses(self.screen(), words.SWITCH_BROWSER_ONLY)

    def test_calling_off_refuses(self):
        self.config.with_user(self.admin).action_turn_off_calling()
        self.refuses(self.screen(), words.SWITCH_CALLING_OFF)

    def test_no_phone_and_many_phones_refuse_in_words(self):
        self.seat.write({'approved': False})
        self.refuses(self.screen(), words.NO_SEAT)
        self.seat.write({'approved': True})
        make_endpoint(self.env, {
            'config_id': self.config.id, 'user_id': self.person.id, 'endpoint_type': 'sipaccount',
            'identity': OTHER_SIP, 'caller_id': LISTED, 'approved': True})
        self.refuses(self.screen(), words.MANY_SEATS)

    def test_a_person_not_on_the_plan_is_refused(self):
        self.plan_row.unlink()
        self.refuses(self.screen(), words.SWITCH_NOT_ON_PLAN)

    def test_a_backup_row_is_not_on_the_plan(self):
        self.plan_row.write({'role': 'backup'})
        self.refuses(self.screen(), words.SWITCH_NOT_ON_PLAN)

    def test_a_plan_row_that_is_also_for_texts_is_not_split(self):
        self.plan_row.write({'use': 'both'})
        self.refuses(self.screen(), words.SWITCH_BOTH_ROW)

    def test_nothing_changes_until_the_box_is_ticked(self):
        self.refuses(self.screen(tick=False), words.TICK_FIRST)

    def test_a_move_that_would_change_anything_else_is_undone(self):
        ConnectUser = type(self.env['connect.user'])
        screen = self.screen()
        with patch.object(ConnectUser, '_sync_provider_mirror', lambda users: None):
            self.refuses(screen, words.SWITCH_FAILED)
        self.assertEqual(self.order(), [self.desk, self.tool])

    def test_a_screen_read_before_a_change_starts_over_and_writes_nothing(self):
        screen = self.screen()
        self.desk_row.write({'sequence': 15})
        result = screen.action_switch()
        self.assertEqual(result['res_id'], screen.id)
        self.assertEqual((screen.notice, screen.confirm_switch), (STARTED_OVER, False))
        self.assertEqual(self.order(), [self.desk, self.tool])
        self.assertEqual(self.plan_row.sequence, 20)

    def test_only_a_system_administrator_and_only_the_one_who_opened_it(self):
        with self.assertRaisesRegex(AccessError, 'Only a system administrator'):
            self.screen(admin=self.person)
        screen = self.screen()
        other = new_test_user(self.env, login='apidaze_switch_other',
                              groups='base.group_user,base.group_system,connect.group_user')
        with self.assertRaises(AccessError):
            screen.with_user(other).action_switch()
        with self.assertRaises(AccessError):
            screen.write({'binding': 'x'})

    def test_the_endpoint_form_opens_it_for_that_person(self):
        action = self.seat.with_user(self.admin).action_open_outbound_switch()
        screen = self.Switch.browse(action['res_id'])
        self.assertEqual((screen.config_id, screen.user_id, screen.target_tool_id),
                         (self.config, self.person, self.tool))
