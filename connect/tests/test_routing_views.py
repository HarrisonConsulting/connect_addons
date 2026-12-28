# -*- coding: utf-8 -*-
"""Connect > Configuration keeps one menu per routing concept, and each
provider's routing form keeps what an administrator acts on on its sheet."""
from lxml import etree

from odoo.tests import TransactionCase, tagged

NOUN_MENUS = {
    'connect.menu_connect_numbers': ('friendly_name', 'label', 'destination', 'callflow', 'callflow_id'),
    'connect.menu_connect_callflows': ('ring_users', 'voicemail_enabled'),
    'connect.menu_connect_extens': ('dst', 'is_published'),
    'connect.menu_connect_callerids': (
        'friendly_name', 'callerid_type', 'status', 'validation_code', 'is_default', 'callerid_users'),
    'connect.menu_connect_message_configuration': ('destination', 'default_values'),
}


@tagged('post_install', '-at_install')
class TestRoutingViews(TransactionCase):

    def _provider_menus(self, noun_xmlid):
        return self.env.ref(noun_xmlid).with_context(active_test=True).child_id

    def test_each_concept_lists_one_entry_per_provider(self):
        for xmlid in NOUN_MENUS:
            menus = self._provider_menus(xmlid)
            with self.subTest(menu=xmlid):
                self.assertEqual(len(menus), len(set(menus.mapped('name'))))
                for menu in menus:
                    self.assertTrue(menu.action, '%s opens nothing' % menu.complete_name)
                    self.assertFalse(menu.child_id, '%s nests further menus' % menu.complete_name)
                    self.assertIn(menu.name, menu.action.name,
                                  'the page %s opens does not name its provider' % menu.complete_name)

    def test_providers_hold_one_header_each(self):
        for menu in self.env.ref('connect.menu_connect_providers').child_id:
            with self.subTest(menu=menu.complete_name):
                self.assertFalse(menu.action)
                self.assertTrue(menu.child_id)

    def test_routing_forms_keep_working_fields_on_the_sheet(self):
        for xmlid, names in NOUN_MENUS.items():
            for menu in self._provider_menus(xmlid):
                model = menu.action.res_model
                arch = etree.fromstring(self.env[model].get_view(view_type='form')['arch'])
                for name in names:
                    for node in arch.xpath('//sheet//field[@name=$name]', name=name):
                        with self.subTest(model=model, field=name):
                            self.assertFalse(node.xpath('ancestor::notebook'),
                                             '%s.%s sits behind a tab' % (model, name))
