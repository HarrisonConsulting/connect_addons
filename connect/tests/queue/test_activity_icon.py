# -*- coding: utf-8 -*-
"""connect.agent.activity icon inference — the glyph read out of the name."""

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestActivityIcon(TransactionCase):

    def _icon_for(self, name, category='unavailable'):
        return self.env['connect.agent.activity'].create({
            'name': name, 'category': category,
        }).icon

    def test_seeded_catalog_is_fully_iconed(self):
        """Every status a site can be in draws as something."""
        catalog = self.env['connect.agent.activity'].with_context(
            active_test=False).search([])
        self.assertTrue(catalog, 'seed catalog missing')
        self.assertFalse(
            catalog.filtered(lambda a: not a.icon).mapped('name'),
            'these statuses would render as a blank badge',
        )

    def test_name_drives_the_glyph(self):
        """A site's own wording gets an icon without anyone typing one."""
        self.assertEqual(self._icon_for('Coffee Break'), 'fa-coffee')
        self.assertEqual(self._icon_for('Out to Lunch'), 'fa-cutlery')
        self.assertEqual(self._icon_for('Team Huddle'), 'fa-calendar')
        self.assertEqual(
            self._icon_for('Product Training', 'unavailable'),
            'fa-graduation-cap',
        )

    def test_narrower_phrase_wins(self):
        """First match wins, so 'Not Ready' must not resolve as 'Ready'."""
        self.assertEqual(self._icon_for('Ready', 'available'), 'fa-check-circle')
        self.assertEqual(self._icon_for('Not Ready'), 'fa-minus-circle')
        # 'Monitoring' and 'Training' both contain 'ring'; the bell belongs to
        # neither.
        self.assertEqual(self._icon_for('Monitoring', 'busy'), 'fa-headphones')
        self.assertEqual(self._icon_for('Ringing', 'transitory'), 'fa-bell')

    def test_category_is_the_floor(self):
        """A name the table does not speak still renders."""
        self.assertEqual(self._icon_for('Zsúrolás', 'busy'), 'fa-phone')
        self.assertEqual(self._icon_for('Zsúrolás', 'offline'), 'fa-power-off')

    def test_a_typed_icon_survives(self):
        """The compute yields to an admin who chose their own glyph."""
        activity = self.env['connect.agent.activity'].create({
            'name': 'Coffee Break', 'category': 'unavailable',
            'icon': 'fa-rocket',
        })
        self.assertEqual(activity.icon, 'fa-rocket')

    def test_renaming_re_infers(self):
        """Rename a status and its glyph follows the new words."""
        activity = self.env['connect.agent.activity'].create({
            'name': 'Coffee Break', 'category': 'unavailable',
        })
        activity.name = 'Out to Lunch'
        self.assertEqual(activity.icon, 'fa-cutlery')
