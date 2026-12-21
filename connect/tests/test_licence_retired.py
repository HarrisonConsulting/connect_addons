# -*- coding: utf-8 -*-
"""Connect keeps working with no licence token, however long it has been installed."""

from odoo import fields
from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install')
class TestLicenceRetired(HttpCase):

    def test_call_and_health_check_work_without_any_licence(self):
        """No token and no licence parameter, installed long ago: nothing is gated."""
        env = self.env
        params = env['ir.config_parameter'].sudo()
        for key in ('oduist_license_server', 'oduist_license.public_key', 'connect.installation_date'):
            self.assertFalse(params.get_param(key), key)
        self.assertNotIn('oduist.license', env)
        params.set_param('connect.instance_uid', 'retired-licence-uid')

        module = env['ir.module.module'].sudo().search([('name', '=', 'connect')])
        env.cr.execute(
            'UPDATE ir_module_module SET create_date = %s WHERE id = %s',
            [fields.Datetime.subtract(fields.Datetime.now(), days=400), module.id],
        )
        module.invalidate_recordset()

        channel = env['connect.channel'].create({
            'sid': 'CAretiredlicence0000000000000000001',
            'caller': '+15551234567',
            'called': '+15559876543',
            'to': '+15559876543',
            'technical_direction': 'inbound',
            'status': 'initiated',
            'duration': 0,
            'call_type': 'phone',
            'sequence_number': 1,
        })
        call_id = env['connect.call'].process_call_event(channel)
        self.assertTrue(call_id)
        self.assertEqual(channel.call.id, call_id)

        env.cr.flush()
        response = self.url_open('/connect/retired-licence-uid/')
        self.assertEqual(response.text, 'True')
