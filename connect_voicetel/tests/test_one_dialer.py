# -*- coding: utf-8 -*-
"""VoiceTel on the one panel, and the migration that keeps a working setup on it.

No call leaves and nothing here is heard. Audio, hold and transfer on a real SIP leg
are the pre-merge check, not these tests.
"""
import importlib.util
import os
import uuid
from unittest.mock import patch

from odoo import api
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATION = os.path.join(_HERE, 'migrations', '19.0.4.2.0', 'post-migration.py')


def _load_migration():
    spec = importlib.util.spec_from_file_location('vt_one_dialer_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Common:
    """A SIP domain and people to hang setups on. No carrier: sync stays off."""

    def _prepare(self):
        self.Settings = self.env['connect.settings'].sudo()
        self.Settings.set_param('voicetel_auto_sync', False)
        self.Settings.set_param('voicetel_phone_enabled', True)
        self.domain = self.env['connect.voicetel.domain'].with_context(no_voicetel_create=True).create({
            'friendly_name': 'One', 'subdomain': 'onedialer', 'sid': 'SDone', 'cred_list_sid': 'CLone'})

    def _has_twilio(self):
        return 'twilio' in self.env['connect.user']._fields['originate_provider'].get_values(self.env)

    def _person(self, login, sip=True, phone=True, **vals):
        odoo_user = new_test_user(self.env, login=login, name=login.title(),
                                  groups='base.group_user,connect.group_user')
        values = {'user': odoo_user.id}
        if sip:
            values.update({'voicetel_username': login.replace('_', ''), 'voicetel_domain': self.domain.id})
        values.update(vals)
        person = self.env['connect.user'].with_context(no_voicetel_create=True, no_clear_cache=True).create(values)
        if sip:
            person.with_context(skip_voicetel_sync=True).write({
                'voicetel_sip_enabled': True, 'voicetel_password': 'digest-' + login,
                'voicetel_phone_enabled': phone})
        return person

    def _tool(self, adapter, name=None, **vals):
        return self.env['connect.tool'].sudo().create(dict({
            'name': name or adapter.title(), 'adapter': adapter, 'company_id': False}, **vals))

    def _row(self, person, tool, **vals):
        return self.env['connect.user.tool'].sudo().create(dict({
            'user_id': person.id, 'tool_id': tool.id, 'role': 'active', 'use': 'both', 'sequence': 10}, **vals))


@tagged('post_install', '-at_install')
class TestOneDialer(_Common, TransactionCase):

    def setUp(self):
        super().setUp()
        self._prepare()
        self.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')]).write({'active': False})
        self.tool = self._tool('voicetel', 'VoiceTel')
        self.person = self._person('vt_one')
        self._row(self.person, self.tool)
        self.Mine = self.env['connect.user'].with_user(self.person.user)

    def test_the_sign_in_is_the_contract_and_names_no_provider(self):
        self.Settings.set_param('voicetel_stun_server', 'stun:stun.example.com')
        token = self.Mine.get_client_token('tab-1')
        self.assertEqual(token['username'], 'vtone')
        self.assertEqual(token['password'], 'digest-vt_one')
        self.assertEqual(token['sip_uri'], 'vtone@onedialer.vml.voice.tel')
        self.assertEqual(token['wss_server'], 'wss://onedialer.vml.voice.tel:8443')
        self.assertEqual(token['display_name'], 'vtone')
        self.assertEqual(token['stun_server'], 'stun:stun.example.com')
        self.assertEqual(token['first_callflow'], 'client')
        self.assertNotIn('provider', token)

    def test_the_instance_is_stable_for_a_tab_and_differs_between_tabs_and_people(self):
        first = self.Mine.get_client_token('tab-1')['instance_id']
        self.assertEqual(first, str(uuid.uuid5(uuid.NAMESPACE_OID, 'connect_voicetel:%s:tab-1' % self.person.user.id)))
        self.assertEqual(self.Mine.get_client_token('tab-1')['instance_id'], first)
        self.assertNotEqual(self.Mine.get_client_token('tab-2')['instance_id'], first)
        other = self._person('vt_one_other')
        self._row(other, self.tool)
        self.assertNotEqual(
            self.env['connect.user'].with_user(other.user).get_client_token('tab-1')['instance_id'], first)

    def test_no_nonce_still_has_an_instance(self):
        self.assertTrue(uuid.UUID(self.Mine.get_client_token()['instance_id']))

    def test_only_the_owner_ever_gets_the_password(self):
        stranger = new_test_user(self.env, login='vt_one_stranger', groups='base.group_user,connect.group_user')
        Stranger = self.env['connect.user'].with_user(stranger)
        with self.assertRaises(AccessError):
            Stranger.with_context(connect_tool_id=self.tool.id).get_client_token('tab-1')
        self.assertFalse(Stranger._voicetel_client_token('tab-1'))
        plain = new_test_user(self.env, login='vt_one_plain', groups='base.group_user')
        self.assertFalse(self.env['connect.user'].with_user(plain)._voicetel_client_token('tab-1'))

    def test_the_stored_password_reads_for_administrators_and_is_not_offered_for_export(self):
        with self.assertRaises(AccessError):
            self.person.with_user(self.person.user).read(['voicetel_password'])
        self.assertNotIn('voicetel_password', self.Mine.fields_get())
        admin = new_test_user(self.env, login='vt_one_admin', groups='base.group_user,connect.group_admin')
        Admin = self.env['connect.user'].with_user(admin)
        self.assertEqual(Admin.browse(self.person.id).voicetel_password, 'digest-vt_one')
        self.assertIs(Admin.fields_get(['voicetel_password'])['voicetel_password']['exportable'], False)

    def test_a_phone_turned_off_gets_no_credential(self):
        self.Settings.set_param('voicetel_phone_enabled', False)
        self.assertEqual(self.Mine.get_client_token('tab-1'), {'token': False})
        self.Settings.set_param('voicetel_phone_enabled', True)
        self.person.with_context(skip_voicetel_sync=True).voicetel_phone_enabled = False
        self.assertEqual(self.Mine.get_client_token('tab-1'), {'token': False})
        self.assertEqual(self.Mine.get_phone_lines('tab-1')['lines'], [])

    def test_the_old_ways_to_the_password_are_gone(self):
        self.assertFalse(hasattr(self.env['res.users'], 'get_voicetel_sip_user_config'))
        self.assertFalse(hasattr(self.env['connect.settings'], 'voicetel_get_phone_settings'))

    def test_the_line_comes_from_the_panel_seam(self):
        lines = self.Mine.get_phone_lines('tab-1')['lines']
        self.assertEqual([line['provider'] for line in lines], ['voicetel'])
        self.assertEqual(lines[0]['token_data']['password'], 'digest-vt_one')

    def test_the_purple_panel_is_out_of_the_bundle(self):
        paths = [path for path, *_rest in self.env['ir.asset']._get_asset_paths('web.assets_backend', {})]
        ours = [path for path in paths if '/connect_voicetel/' in path]
        self.assertEqual(ours, ['/connect_voicetel/static/src/transports/voicetel_transport.js'])

    def _sip_call(self, sid='CAnewcall'):
        return self.env['connect.call'].sudo().create({'voicetel_call_sid': sid})

    def test_a_new_call_carries_the_voicetel_tool(self):
        channel = self.env['connect.channel'].sudo().create({
            'sid': 'CAstamp', 'status': 'ringing', 'technical_direction': 'inbound'})
        Channel = type(self.env['connect.channel'])
        with patch.object(Channel, 'on_voicetel_call_status', return_value=channel):
            self.env['connect.call'].on_voicetel_call_status({'CallSid': 'CAstamp', 'CallStatus': 'ringing'})
        self.assertEqual(channel.call.tool_id, self.tool)

    def test_a_voicetel_row_claims_the_readers_voicetel_row(self):
        mine = self._sip_call().with_user(self.person.user)
        self.assertEqual(mine._widget_tool_claim(), self.tool)
        self.assertEqual(mine._widget_gone_line_key(), 'voicetel')
        stranger = new_test_user(self.env, login='vt_one_nobody', groups='base.group_user,connect.group_user')
        self.assertFalse(self._sip_call('CAother').with_user(stranger)._widget_tool_claim())

    def test_recording_follows_the_panel_setting_and_nothing_else(self):
        self.env.company.sudo().connect_panel_recording = False
        answered = self.env['connect.channel'].with_user(self.person.user).softphone_capabilities('voicetel')
        for action in ('state', 'start', 'pause', 'resume', 'stop'):
            self.assertFalse(answered['recording_%s' % action], action)
        self.assertTrue(answered['hold'] and answered['resume'] and answered['forward'])
        self.env.company.sudo().connect_panel_recording = True
        answered = self.env['connect.channel'].with_user(self.person.user).softphone_capabilities('voicetel')
        self.assertTrue(answered['recording_start'])

    def _leg(self, sid):
        call = self.env['connect.call'].sudo().create({})
        return self.env['connect.channel'].sudo().create({
            'sid': sid, 'status': 'in-progress', 'call': call.id, 'technical_direction': 'inbound',
            'caller_pbx_user': self.person.id, 'caller_user': self.person.user.id})

    def test_a_call_id_the_server_does_not_know_falls_to_the_live_leg(self):
        self._leg('CAlive')
        Channel = self.env['connect.channel'].with_user(self.person.user)
        answer = Channel.hold_softphone_call({'provider': 'voicetel', 'channel_sid': 'not-a-channel@host'})
        self.assertEqual(answer['channel_sid'], 'CAlive')

    def test_a_call_id_in_uuid_form_finds_its_channel(self):
        self._leg('CA' + '1' * 32)
        self._leg('CAother')
        Channel = self.env['connect.channel'].with_user(self.person.user)
        answer = Channel.hold_softphone_call({
            'provider': 'voicetel', 'channel_sid': '11111111-1111-1111-1111-111111111111'})
        self.assertEqual(answer['channel_sid'], 'CA' + '1' * 32)

    def test_moving_a_party_never_guesses_between_two_live_legs(self):
        self._leg('CAone')
        self._leg('CAtwo')
        Channel = self.env['connect.channel'].with_user(self.person.user)
        with self.assertRaisesRegex(UserError, 'two calls up'):
            Channel._voicetel_control_channel({'channel_sid': 'not-a-channel@host'}, exact=True)

    def test_no_live_leg_is_said_in_words(self):
        Channel = self.env['connect.channel'].with_user(self.person.user)
        with self.assertRaisesRegex(UserError, 'no live call'):
            Channel._voicetel_control_channel({'channel_sid': 'not-a-channel@host'})


@tagged('post_install', '-at_install')
class TestOneDialerMigration(_Common, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.script = _load_migration()

    def setUp(self):
        super().setUp()
        self._prepare()
        # Nobody else's setup or tools in the way of what these tests count.
        self.env['connect.user'].with_context(active_test=False).search(
            [('voicetel_sip_enabled', '=', True)]).with_context(skip_voicetel_sync=True).write(
                {'voicetel_sip_enabled': False})
        tools = self.env['connect.tool'].sudo().with_context(active_test=False).search(
            [('adapter', 'in', ('voicetel', 'twilio'))])
        self.env['connect.user.tool'].sudo().with_context(connect_skip_provider_mirror=True).search(
            [('tool_id', 'in', tools.ids)]).unlink()
        tools.unlink()
        ConnectUser = type(self.env['connect.user'])
        mint = ConnectUser.get_client_token

        @api.model
        def get_client_token(model, nonce=False):
            if model._get_phone_provider() == 'twilio':
                return {'token': 'loopback', 'first_callflow': 'client'}
            return mint(model, nonce)

        patcher = patch.object(ConnectUser, 'get_client_token', get_client_token)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _migrate(self):
        self.script.migrate(self.env.cr, '19.0.4.1.1')
        self.env.invalidate_all()

    def _rows(self, person):
        return [(row.tool_id.adapter, row.use, row.role, row.sequence)
                for row in person.tool_assignment_ids.sorted(lambda row: (row.sequence, row.id))]

    def _voicetel_tools(self):
        return self.env['connect.tool'].with_context(active_test=False).search([('adapter', '=', 'voicetel')])

    def _callflows(self, person):
        return self.env['connect.voicetel.user_callflow'].search([('user', '=', person.id)])

    def _production_shaped(self, login='vt_prod'):
        """One Twilio row for both, a VoiceTel SIP setup, the voicemail flag on."""
        person = self._person(login)
        self.twilio = self.env['connect.tool'].sudo().search([('adapter', '=', 'twilio')], limit=1) \
            or self._tool('twilio', 'Desk')
        self._row(person, self.twilio)
        person.with_context(skip_voicetel_sync=True).voicemail_enabled = True
        self._callflows(person).filtered(lambda flow: flow.callflow_type == 'voicemail').unlink()
        self.env.invalidate_all()
        self.assertEqual(person.originate_provider, 'twilio')
        self.assertEqual(person.message_provider, 'twilio')
        return person

    def _skip_without_twilio(self):
        if not self._has_twilio():
            self.skipTest('Needs connect_twilio')

    def test_the_production_shape_gets_a_second_line_and_nothing_else_moves(self):
        self._skip_without_twilio()
        person = self._production_shaped()
        twilio_row = person.tool_assignment_ids
        before = twilio_row.read(['tool_id', 'use', 'role', 'sequence', 'write_date'])
        flows = self._callflows(person)

        self._migrate()

        self.assertEqual(self._rows(person), [('twilio', 'both', 'active', 10), ('voicetel', 'voice', 'active', 20)])
        self.assertEqual(twilio_row.read(['tool_id', 'use', 'role', 'sequence', 'write_date']), before)
        self.assertEqual(person.originate_provider, 'twilio')
        self.assertEqual(person.message_provider, 'twilio')
        self.assertTrue(person.voicemail_enabled)
        self.assertEqual(self._callflows(person), flows)
        self.assertFalse(self._callflows(person).filtered(lambda flow: flow.callflow_type == 'voicemail'))
        lines = self.env['connect.user'].with_user(person.user).get_phone_lines('tab-1')['lines']
        self.assertEqual([line['provider'] for line in lines], ['twilio', 'voicetel'])

    def test_running_it_again_changes_nothing(self):
        self._skip_without_twilio()
        person = self._production_shaped()
        self._migrate()
        rows = person.tool_assignment_ids
        before = rows.read(['tool_id', 'use', 'role', 'sequence', 'write_date'])
        tools = self._voicetel_tools()
        self._migrate()
        self.assertEqual(person.tool_assignment_ids, rows)
        self.assertEqual(rows.read(['tool_id', 'use', 'role', 'sequence', 'write_date']), before)
        self.assertEqual(self._voicetel_tools(), tools)

    def test_a_twilio_only_person_sees_no_change(self):
        self._skip_without_twilio()
        self._production_shaped()
        person = self._person('vt_twonly', sip=False)
        self._row(person, self.twilio)
        self._migrate()
        self.assertEqual(self._rows(person), [('twilio', 'both', 'active', 10)])
        lines = self.env['connect.user'].with_user(person.user).get_phone_lines('tab-1')['lines']
        self.assertEqual([line['provider'] for line in lines], ['twilio'])

    def test_the_tool_is_made_once_with_no_company_and_only_when_someone_needs_it(self):
        self._migrate()
        self.assertFalse(self._voicetel_tools())
        self._skip_without_twilio()
        self._production_shaped('vt_prod_a')
        self._production_shaped('vt_prod_b')
        self._migrate()
        tool = self._voicetel_tools()
        self.assertEqual(len(tool), 1)
        self.assertFalse(tool.company_id)
        self.assertEqual(tool.name, 'VoiceTel')

    def test_an_existing_tool_is_used(self):
        self._skip_without_twilio()
        tool = self._tool('voicetel', 'Ours')
        person = self._production_shaped()
        self._migrate()
        self.assertEqual(self._voicetel_tools(), tool)
        self.assertIn(tool, person.tool_assignment_ids.tool_id)

    def test_a_turned_off_tool_is_left_off_and_the_person_is_told_why(self):
        self._skip_without_twilio()
        tool = self._tool('voicetel', 'Off', active=False)
        person = self._production_shaped()
        with self.assertLogs(self.script._logger, 'WARNING') as logs:
            self._migrate()
        self.assertIn('no live voicetel tool', logs.output[0])
        self.assertEqual(self._rows(person), [('twilio', 'both', 'active', 10)])
        self.assertFalse(tool.active)

    def test_a_tool_of_another_company_is_not_their_line(self):
        self._skip_without_twilio()
        other = self.env['res.company'].create({'name': 'Elsewhere'})
        self._tool('voicetel', 'Theirs', company_id=other.id)
        person = self._production_shaped()
        with self.assertLogs(self.script._logger, 'WARNING') as logs:
            self._migrate()
        self.assertIn('no live voicetel tool', logs.output[0])
        self.assertEqual(self._rows(person), [('twilio', 'both', 'active', 10)])

    def _stored(self, person, voice, message):
        """A selection with no row behind it, as older data has."""
        self.env.cr.execute(
            'UPDATE connect_user SET originate_provider = %s, message_provider = %s WHERE id = %s',
            (voice, message, person.id))
        self.env.invalidate_all()

    def test_what_is_stored_becomes_explicit_rows_first(self):
        self._skip_without_twilio()
        twilio = self._tool('twilio', 'Desk')
        person = self._person('vt_rowless')
        self._stored(person, 'twilio', 'twilio')
        self._migrate()
        self.assertEqual(self._rows(person), [('twilio', 'both', 'active', 10), ('voicetel', 'voice', 'active', 20)])
        self.assertEqual(person.tool_assignment_ids.sorted('sequence')[0].tool_id, twilio)
        self.assertEqual(person.originate_provider, 'twilio')
        self.assertEqual(person.message_provider, 'twilio')

    def test_a_stored_voicetel_voice_with_twilio_messages(self):
        self._skip_without_twilio()
        self._tool('twilio', 'Desk')
        person = self._person('vt_split')
        self._stored(person, 'voicetel', 'twilio')
        self._migrate()
        self.assertEqual(self._rows(person), [('twilio', 'message', 'active', 10), ('voicetel', 'voice', 'active', 20)])
        self.assertEqual(person.originate_provider, 'voicetel')
        self.assertEqual(person.message_provider, 'twilio')

    def test_stored_voicetel_for_everything_is_one_row(self):
        self._tool('voicetel', 'VoiceTel')
        person = self._person('vt_only')
        self._stored(person, 'voicetel', 'voicetel')
        self._migrate()
        self.assertEqual(self._rows(person), [('voicetel', 'both', 'active', 10)])
        self.assertEqual(person.originate_provider, 'voicetel')
        self.assertEqual(person.message_provider, 'voicetel')

    def test_nothing_stored_would_change_their_selection_so_it_refuses(self):
        self._tool('voicetel', 'VoiceTel')
        person = self._person('vt_unselected')
        self._stored(person, None, None)
        with self.assertLogs(self.script._logger, 'WARNING') as logs:
            self._migrate()
        self.assertIn('connect.user %s' % person.id, logs.output[0])
        self.assertIn('voice provider', logs.output[0])
        self.assertFalse(person.tool_assignment_ids)
        self.assertFalse(person.originate_provider)

    def test_a_stored_message_row_is_not_rewritten_to_back_it(self):
        self._skip_without_twilio()
        twilio = self._tool('twilio', 'Desk')
        person = self._person('vt_voiceonly')
        self._row(person, twilio, use='voice')
        self._stored(person, 'twilio', 'twilio')
        with self.assertLogs(self.script._logger, 'WARNING') as logs:
            self._migrate()
        self.assertIn('not rewritten', logs.output[0])
        self.assertEqual(self._rows(person), [('twilio', 'voice', 'active', 10)])

    def test_a_backup_row_alone_would_change_the_mirror_so_it_refuses(self):
        self._skip_without_twilio()
        twilio = self._tool('twilio', 'Desk')
        person = self._person('vt_backup')
        self._row(person, twilio, role='backup')
        self._stored(person, 'twilio', 'twilio')
        with self.assertLogs(self.script._logger, 'WARNING'):
            self._migrate()
        self.assertEqual(self._rows(person), [('twilio', 'both', 'backup', 10)])

    def test_a_stored_selection_the_rows_disagree_with_is_refused(self):
        self._skip_without_twilio()
        twilio = self._tool('twilio', 'Desk')
        self._tool('voicetel', 'VoiceTel')
        person = self._person('vt_stale')
        self._row(person, twilio)
        self._stored(person, 'voicetel', 'twilio')
        with self.assertLogs(self.script._logger, 'WARNING') as logs:
            self._migrate()
        self.assertIn('voice provider', logs.output[0])
        self.assertEqual(self._rows(person), [('twilio', 'both', 'active', 10)])
        self.assertEqual(person.originate_provider, 'voicetel')

    def test_a_refusal_rolls_back_only_that_person(self):
        self._skip_without_twilio()
        person = self._production_shaped('vt_prod_ok')
        refused = self._person('vt_prod_no')
        self._stored(refused, None, None)
        with self.assertLogs(self.script._logger, 'WARNING'):
            self._migrate()
        self.assertEqual(len(person.tool_assignment_ids), 2)
        self.assertFalse(refused.tool_assignment_ids)

    def test_a_voicetel_row_of_any_kind_is_left_as_it_is(self):
        self._skip_without_twilio()
        person = self._production_shaped()
        tool = self._tool('voicetel', 'VoiceTel')
        backup = self._row(person, tool, role='backup', use='message', sequence=99)
        before = backup.read(['use', 'role', 'sequence', 'write_date'])
        self._migrate()
        self.assertEqual(len(person.tool_assignment_ids), 2)
        self.assertEqual(backup.read(['use', 'role', 'sequence', 'write_date']), before)

    def test_a_half_filled_setup_is_not_a_setup(self):
        self._skip_without_twilio()
        self._tool('twilio', 'Desk')
        person = self._person('vt_half', sip=False, voicetel_username='half')
        self._migrate()
        self.assertFalse(person.tool_assignment_ids)

    def test_a_fresh_install_does_nothing(self):
        self._skip_without_twilio()
        person = self._production_shaped()
        self.script.migrate(self.env.cr, None)
        self.env.invalidate_all()
        self.assertEqual(len(person.tool_assignment_ids), 1)


@tagged('post_install', '-at_install')
class TestOneDialerTour(_Common, HttpCase):

    def setUp(self):
        super().setUp()
        self._prepare()
        self.env['connect.tool'].sudo().search([('adapter', 'in', ('voicetel', 'twilio'))]).write({'active': False})
        self.tool = self._tool('voicetel', 'VoiceTel')
        self.partner = self.env['res.partner'].create({'name': 'Number Holder', 'phone': '+12025550199'})
        self.originated = []
        case = self
        ConnectUser = type(self.env['connect.user'])
        mint = ConnectUser.get_client_token

        @api.model
        def get_client_token(model, nonce=False):
            if model._get_phone_provider() == 'twilio':
                return {'token': 'loopback', 'outgoing_callerid': '+15550100', 'first_callflow': 'client'}
            return mint(model, nonce)

        @api.model
        def originate_call(model, *args, **kwargs):
            case.originated.append(args)
            return True

        for active in (
                patch.object(ConnectUser, 'get_client_token', get_client_token),
                patch.object(type(self.env['connect.settings']), 'originate_call', originate_call)):
            active.start()
            self.addCleanup(active.stop)

    def _ready(self, person):
        self.env['ir.ui.menu'].with_user(person.user).load_web_menus('')

    def test_the_migrated_person_sees_two_lines_and_the_from_row(self):
        if not self._has_twilio():
            self.skipTest('Needs connect_twilio')
        person = self._person('vt_tour_two')
        self._row(person, self._tool('twilio', 'Desk'), sequence=10)
        self._row(person, self.tool, use='voice', sequence=20)
        self._ready(person)
        self.start_tour('/odoo', 'connect_voicetel_two_lines', login='vt_tour_two')

    def test_a_twilio_only_person_sees_no_from_row(self):
        if not self._has_twilio():
            self.skipTest('Needs connect_twilio')
        person = self._person('vt_tour_one', sip=False)
        self._row(person, self._tool('twilio', 'Desk'))
        self._ready(person)
        self.start_tour('/odoo', 'connect_voicetel_one_line', login='vt_tour_one')

    def test_a_click_on_a_phone_field_stays_in_this_browser(self):
        person = self._person('vt_tour_click')
        self._row(person, self.tool)
        self._ready(person)
        self.start_tour('/odoo/res.partner/%d' % self.partner.id, 'connect_voicetel_click_stays_here',
                        login='vt_tour_click')
        self.assertEqual(self.originated, [])

    def test_with_no_phone_a_phone_field_is_a_plain_link(self):
        if self._has_twilio():
            self.skipTest('Twilio answers this itself when it is installed')
        person = self._person('vt_tour_none', sip=False)
        self._ready(person)
        self.start_tour('/odoo/res.partner/%d' % self.partner.id, 'connect_voicetel_no_phone_tel_link',
                        login='vt_tour_none')
        self.assertEqual(self.originated, [])
