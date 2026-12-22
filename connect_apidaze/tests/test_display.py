"""A phone number is shown as its last four digits and nothing else, wherever a person reads one.

The whole number stays on the row, because a call needs it. Customer lists and forms show only the
computed fields. The company's own listed numbers and caller IDs are business numbers and stay whole.
"""
from lxml import etree

from odoo.tests import TransactionCase, new_test_user, tagged

from ..tools.privacy import last4
from .fixtures import ENDPOINT, build_line, live_carrier, record_call, sip_phone

NUMBER = '+12025551234'
# Per model, the stored fields that hold a person's whole number. No customer view may show one.
WHOLE = {
    'connect.apidaze.endpoint': {'identity'},
    'connect.apidaze.intent': {'destination', 'endpoint'},
    'connect.apidaze.inbound': {'caller', 'forwarded_to'},
}


@tagged('post_install', '-at_install')
class TestDisplay(TransactionCase):
    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='display_agent', groups='base.group_user,connect.group_user')
        self.config, self.seat = build_line(self.env, self.user)
        self.endpoint = sip_phone(self.env, self.config, self.user, identity='12025555073@sip.invalid')

    def test_last4_handles_what_people_type(self):
        for value, shown in ((NUMBER, '•••• 1234'), ('2025551234', '•••• 1234'), ('+1 (202) 555-1234', '•••• 1234'),
                             ('1234', '••••'), ('123', '••••'), ('', ''), (None, ''), ('no digits', '')):
            with self.subTest(value=value):
                self.assertEqual(last4(value), shown)

    def test_a_phone_shows_its_last_four_and_nothing_more(self):
        self.assertEqual(self.endpoint.identity_display, '•••• 5073@sip.invalid')
        self.assertEqual(self.endpoint.display_name, '•••• 5073@sip.invalid')
        self.assertFalse(ENDPOINT[1:] in self.endpoint.display_name or ENDPOINT in self.endpoint.display_name)

    def test_a_many2one_to_a_phone_never_spells_the_number(self):
        found = self.env['connect.apidaze.endpoint'].name_search('12025555073')
        self.assertEqual(found, [(self.endpoint.id, '•••• 5073@sip.invalid')])

    def test_an_internet_phone_account_is_not_a_number_and_shows_as_it_is(self):
        endpoint = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': 'person@sip.invalid', 'caller_id': ENDPOINT})
        self.assertEqual((endpoint.identity_display, endpoint.display_name), ('person@sip.invalid', 'person@sip.invalid'))

    def test_a_sip_account_whose_user_part_is_a_phone_number_shows_its_last_four_digits(self):
        endpoint = self.env['connect.apidaze.endpoint'].create({
            'config_id': self.config.id, 'user_id': self.user.id, 'endpoint_type': 'sipaccount',
            'identity': '17035550143@sip.invalid', 'caller_id': ENDPOINT})
        self.assertEqual((endpoint.identity_display, endpoint.display_name),
                         ('•••• 0143@sip.invalid', '•••• 0143@sip.invalid'))

    def test_a_call_shows_the_phone_and_the_number_called_by_their_last_four(self):
        call = record_call(self.env, self.endpoint)
        call.write({'destination': NUMBER})
        self.assertEqual((call.endpoint_display, call.destination_display), ('•••• 5073@sip.invalid', '•••• 1234'))
        self.assertEqual(call.caller, self.endpoint.caller_id, 'The caller ID is the plan\'s own number.')

    def test_an_incoming_call_shows_the_caller_and_the_forward_by_their_last_four(self):
        self.env['connect.apidaze.number']._apply_listed(self.config, ['+12025550199'])
        number = self.config._number_rows()
        row = self.env['connect.apidaze.inbound'].sudo().create({
            'config_id': self.config.id, 'company_id': self.config.company_id.id, 'tool_id': self.config.tool_id.id,
            'number_id': number.id, 'sid': '11111111-1111-4111-8111-111111111111', 'caller': NUMBER,
            'forwarded_to': '+12025559876', 'deadline': '2030-01-01 00:00:00'})
        self.assertEqual((row.caller_display, row.forwarded_display), ('•••• 1234', '•••• 9876'))
        row.write({'caller': False, 'forwarded_to': False})
        self.assertFalse(row.caller_display or row.forwarded_display)

    def test_no_customer_view_or_list_shows_a_whole_number(self):
        names = self.env['ir.model.data'].sudo().search([
            ('module', '=', 'connect_apidaze'), ('model', '=', 'ir.ui.view')])
        seen = {}
        for data in names:
            view = self.env['ir.ui.view'].browse(data.res_id)
            if view.model not in WHOLE:
                continue
            fields_shown = {node.get('name') for node in etree.fromstring(view.arch.encode()).iter('field')}
            seen[data.name] = fields_shown & WHOLE[view.model]
        self.assertTrue(seen, 'The scan found no views, so it is not looking.')
        self.assertEqual({name: shown for name, shown in seen.items() if shown}, {})

    def test_the_scan_would_catch_one(self):
        arch = '<list><field name="identity"/><field name="identity_display"/></list>'
        shown = {node.get('name') for node in etree.fromstring(arch).iter('field')}
        self.assertEqual(shown & WHOLE['connect.apidaze.endpoint'], {'identity'})

    def test_the_customer_views_show_the_last_four_in_their_place(self):
        for name, shown in (('view_connect_apidaze_endpoint_list', 'identity_display'),
                            ('view_connect_apidaze_endpoint_form', 'identity_display'),
                            ('view_connect_apidaze_intent_list', 'endpoint_display'),
                            ('view_connect_apidaze_intent_list', 'destination_display'),
                            ('view_connect_apidaze_intent_form', 'endpoint_display'),
                            ('view_connect_apidaze_intent_form', 'destination_display')):
            with self.subTest(name=name, shown=shown):
                self.assertIn('name="%s"' % shown, self.env.ref('connect_apidaze.' + name).arch)

    def test_a_search_cannot_be_used_to_read_a_number_off_the_screen(self):
        for name in ('view_connect_apidaze_endpoint_search', 'view_connect_apidaze_intent_search'):
            arch = self.env.ref('connect_apidaze.' + name).arch
            for field in ('identity', 'destination'):
                self.assertNotIn('name="%s"' % field, arch)


@tagged('post_install', '-at_install')
class TestSettingsStatus(TransactionCase):
    """The one status line in Settings: whether calling is on, and the button that checks the account."""

    def setUp(self):
        super().setUp()
        live_carrier(self)
        self.user = new_test_user(self.env, login='settings_agent', groups='base.group_user,connect.group_user')
        self.config, self.endpoint = build_line(self.env, self.user)

    def settings(self):
        return self.env['res.config.settings'].create({'apidaze_config_id': self.config.id})

    def test_calling_off_says_so(self):
        self.assertFalse(self.settings().apidaze_dial_enabled)
        self.config._turn_on_dialing()
        self.assertTrue(self.settings().apidaze_dial_enabled)
        self.assertTrue(self.settings()._fields['apidaze_dial_enabled'].readonly)

    def test_the_status_line_is_on_the_block_and_is_not_an_input(self):
        arch = self.env.ref('connect_apidaze.res_config_settings_view_form_connect_apidaze').arch
        self.assertIn('name="apidaze_dial_enabled"', arch)
        self.assertIn('name="action_apidaze_check_account"', arch)
        self.assertIn('Set up calling', arch)
        self.assertIn('Add a person', arch)
