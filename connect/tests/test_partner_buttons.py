# -*- coding: utf-8 -*-
"""Calls and Texts lead the contact's button box."""

from lxml import etree

from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestPartnerButtons(TransactionCase):

    def test_calls_and_texts_lead_the_button_box(self):
        user = new_test_user(
            self.env, login='connect_buttons_user',
            groups='base.group_user,connect.group_user')
        form = self.env['res.partner'].with_user(user).get_view(
            self.env.ref('base.view_partner_form').id, 'form')
        box = etree.fromstring(form['arch']).xpath("//div[@name='button_box']")[0]
        buttons = [child for child in box if child.tag == 'button']
        first, second = (
            [field.get('name') for field in button.iter('field')]
            for button in buttons[:2])
        self.assertEqual(first, ['connect_calls_count'])
        self.assertEqual(second, ['connect_messages_count'])
        self.assertEqual(buttons[1].find('field').get('string'), 'Texts')
