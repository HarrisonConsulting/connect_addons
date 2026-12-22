# -*- coding: utf-8 -*-
"""How many phones the backend bundle mounts.

The goal is one. Today connect_freeswitch mounts another when installed. Moving it
onto the core panel means removing it from EXTRA_DIALERS, and this test fails until
that is done.
"""

import re

from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_open

CORE_DIALER = 'connectPhone'
EXTRA_DIALERS = {
    'connect_freeswitch': 'connect_freeswitch.PhonePanel',
}
MAIN_COMPONENTS = r"""registry\.category\(\s*["']main_components["']\s*\)"""
ALIAS = re.compile(r'(\w+)\s*=\s*' + MAIN_COMPONENTS)
ADD = r"""\s*\.add\(\s*["']([^"']+)["']\s*,\s*\{\s*Component:\s*(\w+)"""


def phone_mounts(source):
    """Names added to main_components whose component is a phone."""
    receivers = [MAIN_COMPONENTS, *map(re.escape, ALIAS.findall(source))]
    return {
        name
        for receiver in receivers
        for name, component in re.findall(receiver + ADD, source)
        if 'Phone' in component
    }


@tagged('post_install', '-at_install')
class TestDialerCount(TransactionCase):

    def _bundled_mounts(self):
        mounts = {}
        paths = self.env['ir.asset']._get_asset_paths('web.assets_backend', {})
        for path, *_rest in paths:
            if not path.endswith('.js'):
                continue
            with file_open(path.lstrip('/')) as handle:
                source = handle.read()
            if 'main_components' in source:
                for name in phone_mounts(source):
                    mounts[name] = path
        return mounts

    def test_scan_tells_a_phone_from_anything_else(self):
        self.assertEqual(phone_mounts("""
            const mainComponents = registry.category("main_components")
            sysTrayRegistry.add('connectPhoneSysTray', {Component: PhoneSysTray, props: {bus}})
            mainComponents.add('connectPhone', {Component: Phone, props: {bus}})
            registry.category("main_components").add("panel", {
                Component: PhonePanel,
            });
            registry.category("main_components").add('popup', {Component: ActiveCallsPopup})
        """), {'connectPhone', 'panel'})

    def test_bundle_mounts_the_core_dialer_and_the_known_others(self):
        installed = self.env['ir.module.module'].search([
            ('name', 'in', list(EXTRA_DIALERS)), ('state', '=', 'installed'),
        ]).mapped('name')
        expected = {CORE_DIALER} | {EXTRA_DIALERS[name] for name in installed}
        self.assertEqual(set(self._bundled_mounts()), expected)
