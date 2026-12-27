# -*- coding: utf-8 -*-
"""Messages opens the conversations; the raw log and sessions are technical."""

from odoo.tests import HttpCase, TransactionCase, tagged


def _visible_actions(env, user):
    """The menus the web client gets outside debug (no request: no debug)."""
    menus = env['ir.ui.menu'].with_user(user).load_web_menus(False)
    return {
        menu['xmlid']: menu
        for menu in menus.values()
        if isinstance(menu, dict) and menu.get('xmlid')
    }


@tagged('post_install', '-at_install')
class TestMessagesMenu(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = cls.env['res.users'].create({
            'name': 'Connect Messages User',
            'login': 'connect_messages_user',
            'group_ids': [(6, 0, [
                cls.env.ref('base.group_user').id,
                cls.env.ref('connect.group_user').id,
            ])],
        })
        cls.admin = cls.env.ref('base.user_admin')
        cls.tech_user = cls.env['res.users'].create({
            'name': 'Connect Technical Admin',
            'login': 'connect_messages_tech',
            'group_ids': [(6, 0, [
                cls.env.ref('base.group_user').id,
                cls.env.ref('base.group_no_one').id,
                cls.env.ref('connect.group_admin').id,
            ])],
        })

    def test_messages_opens_the_conversations(self):
        menu = self.env.ref('connect_pbx.connect_conversation_menu')
        self.assertEqual(menu.name, 'Messages')
        self.assertEqual(menu.parent_id, self.env.ref('connect.menu_connect_root'))
        self.assertEqual(menu.action, self.env.ref('connect_pbx.action_connect_conversation'))
        self.assertFalse(menu.child_id, 'Messages opens directly, it is not a dropdown')

    def test_raw_log_is_technical(self):
        technical = self.env.ref('connect.connect_debug_menu')
        self.assertEqual(self.env.ref('connect.menu_connect_messages').parent_id, technical)
        session_menu = self.env.ref('connect_twilio.conversation_session_menu', raise_if_not_found=False)
        if session_menu:
            self.assertEqual(session_menu.parent_id, technical)

    def test_everyday_menu(self):
        """Outside debug, a Connect user sees Messages and not the raw log."""
        raw_log = self.env.ref('connect.action_connect_message')
        for user in (self.user, self.admin):
            visible = _visible_actions(self.env, user)
            self.assertIn('connect_pbx.connect_conversation_menu', visible, user.login)
            self.assertNotIn('connect.menu_connect_messages', visible, user.login)
            self.assertNotIn('connect.connect_messaging_menu', visible,
                             'an empty Messaging header is not shown')
            self.assertNotIn('connect_twilio.conversation_session_menu', visible, user.login)
            self.assertFalse(
                [m for m in visible.values() if m.get('actionID') == raw_log.id],
                'no everyday menu opens the raw message log')

    def test_debug_menu_reaches_the_raw_log(self):
        visible_ids = self.env['ir.ui.menu'].with_user(self.tech_user)._visible_menu_ids(debug=True)
        self.assertIn(self.env.ref('connect.connect_debug_menu').id, visible_ids)
        self.assertIn(self.env.ref('connect.menu_connect_messages').id, visible_ids)


@tagged('post_install', '-at_install')
class TestTextsButton(TransactionCase):
    """The contact's Texts count is what its button opens."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env['res.partner'].create(
            {'name': 'Texts Contact', 'phone': '+15550003333'})
        conversation = cls.env['connect.conversation'].get_or_create(
            'sms', '+15550001111', '+15550003333', partner=cls.partner)
        cls.message = cls.env['connect.message'].create({
            'status': 'received',
            'from_number': '+15550003333',
            'to_number': '+15550001111',
            'body': 'No contact on this one',
            'conversation_id': conversation.id,
        })
        cls.message.partner = False

    def test_texts_count_includes_linked_conversation(self):
        self.assertFalse(self.message.partner)
        self.assertEqual(self.partner.connect_messages_count, 1)

    def test_texts_count_matches_what_the_button_opens(self):
        action = self.partner.action_connect_conversations()
        found = self.env['connect.conversation'].search(action['domain'])
        self.assertEqual(len(found), self.partner.connect_messages_count)
        self.assertEqual(action['name'], 'Texts')

    def test_child_contact_conversation_counts_on_the_company(self):
        company = self.env['res.partner'].create(
            {'name': 'Texts Company', 'is_company': True})
        child = self.env['res.partner'].create(
            {'name': 'Texts Child', 'parent_id': company.id, 'phone': '+15550004444'})
        self.env['connect.conversation'].get_or_create(
            'sms', '+15550001111', '+15550004444', partner=child)
        self.assertEqual(company.connect_messages_count, 1)
        action = company.action_connect_conversations()
        self.assertEqual(
            self.env['connect.conversation'].search_count(action['domain']),
            company.connect_messages_count)


@tagged('post_install', '-at_install')
class TestMessagesTour(HttpCase):

    def test_messages_tour(self):
        partner = self.env['res.partner'].create({'name': 'Tour Contact', 'phone': '+15550002222'})
        conversation = self.env['connect.conversation'].get_or_create(
            'sms', '+15550001111', '+15550002222', partner=partner)
        self.env['connect.message'].create({
            'direction': 'incoming',
            'status': 'received',
            'from_number': '+15550002222',
            'to_number': '+15550001111',
            'body': 'Hello from the tour',
            'conversation_id': conversation.id,
        })
        # Start inside the Connect app, on its first Calls entry.
        calls = self.env['ir.ui.menu'].search([
            ('parent_id', 'child_of', self.env.ref('connect.menu_connect_calls').id),
            ('action', '!=', False),
        ], order='sequence, id', limit=1)
        self.start_tour(f'/odoo/action-{calls.action.id}', 'connect_pbx_messages_tour',
                        login=self.env.ref('base.user_admin').login)
