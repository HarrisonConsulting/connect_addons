"""The set-up wizard in a browser, up to the verification text."""
from unittest.mock import patch

from odoo.tests import HttpCase, new_test_user, tagged

from ..tools.textable_client import TextableClient


@tagged('post_install', '-at_install')
class TestTextableOnboardingTour(HttpCase):
    def test_setup_steps(self):
        admin = new_test_user(self.env, login='textable-onboarding-tour',
                              groups='base.group_user,base.group_system')
        self.env['connect.settings'].set_param('textable_base_url', 'https://synthetic.textable.app')
        self.env['connect.settings'].set_param('textable_organization_id', 'synthetic-org')
        self.env['ir.config_parameter'].sudo().set_param('connect.api_url', 'https://odoo.example.com')
        number = self.env['connect.textable.number'].create({
            'name': 'Tour sender', 'phone_number': '+12015550121',
            'textable_user_id': 'synthetic-user',
        })
        action = self.env.ref('connect_textable.action_textable_onboarding')
        # Patched at the client, not at requests: the browser's devtools
        # connection goes through requests too.
        with patch.object(TextableClient, '_request') as textable:
            self.start_tour('/odoo/action-%s' % action.id,
                            'textable_onboarding_setup', login=admin.login)
        textable.assert_not_called()
        wizard = self.env['connect.textable.onboarding'].search([('create_uid', '=', admin.id)])
        self.assertEqual(len(wizard), 1)
        self.assertEqual(wizard.number_id, number)
        self.assertEqual(wizard.step, '3')
        self.assertFalse(wizard.sudo().relay_url)
        relay = self.env['connect.textable.relay'].sudo().search([('textable_user_id', '=', 'synthetic-user')])
        self.assertTrue(relay.token_hash)
        self.assertEqual(relay.public_origin, 'https://odoo.example.com')
