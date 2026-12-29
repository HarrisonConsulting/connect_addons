# -*- coding: utf-8 -*-
"""A voicemail and a parked call when another transaction changes the same rows."""
from unittest.mock import patch

from odoo import Command
from odoo.service.model import retrying
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common_race import RaceCase


@tagged('post_install', '-at_install')
class TestArrivalRace(RaceCase):

    PARAMS = {'openai_api_key': False, 'recording_storage': 'odoo_filestore', 'park_timeout': 300}

    def setUp(self):
        super().setUp()
        with self.committed() as env:
            user = env['res.users'].with_context(no_reset_password=True).create({
                'name': self.tag, 'login': '%s@example.com' % self.tag, 'email': '%s@example.com' % self.tag})
            env['connect.user'].with_context(no_twilio_create=True, no_voicetel_create=True).create(
                {'user': user.id, 'voicemail_email_enabled': True})
            call = env['connect.call'].create(dict(
                self.call_values(), status='no-answer', called_users=[Command.set(user.ids)]))
            leg = env['connect.channel'].create({
                'call': call.id, 'sid': self.tag, 'status': 'in-progress', 'technical_direction': 'inbound'})
            self.user_id, self.call_id, self.leg_id = user.id, call.id, leg.id
            self.office = env.company.email
            env.company.email = 'office@example.com'

    def _remove(self):
        with self.committed() as env:
            env.company.email = self.office
            env['connect.park_slot'].search([('call', '=', self.call_id)]).write(
                {'call': False, 'caller_channel_sid': False, 'parked_by': False, 'parked_at': False,
                 'retrieve_leg_ref': False, 'retrieving_user': False, 'rang_back': False})
            env['mail.mail'].search([('email_to', 'like', self.tag)]).unlink()
        super()._remove()
        with self.committed() as env:
            user = env['res.users'].browse(self.user_id)
            user.connect_user.with_context(no_twilio_create=True, no_voicetel_create=True).unlink()
            user.unlink()

    def test_a_voicemail_step_that_loses_is_done_on_the_replay_and_the_email_goes_once(self):
        stored = []

        def store(call):
            """Keep the file, while another transaction changes a leg this step writes."""
            self.arrive()
            call.channels.write({'duration': 9})
            stored.append(call.env['ir.attachment'].sudo().create({
                'name': self.tag, 'raw': b'ID3', 'res_model': call._name, 'res_id': call.id}).id)
            call.voicemail_attachment_id = stored[-1]

        def callback():
            call = env['connect.call'].browse(self.call_id)
            call.write({'voicemail_url': 'https://carrier.test/voicemail', 'voicemail_duration': 9})
            call._on_voicemail_arrival(self.tag)
            tries.append(1)

        tries = []
        self.during = [lambda other: other['connect.channel'].browse(self.leg_id).write({'status': 'completed'})]
        with self.job() as env, mute_logger('odoo.sql_db', 'odoo.service.model'), patch.object(
                type(env['connect.call']), '_store_voicemail_as_attachment', store):
            retrying(callback, env)
        self.assertFalse(self.during)
        self.assertEqual(len(tries), 1, 'the callback that lost did not finish')
        with self.committed() as env:
            call = env['connect.call'].browse(self.call_id)
            self.assertEqual(call.voicemail_attachment_id.id, stored[-1])
            self.assertTrue(call.voicemail_stage_id)
            self.assertEqual((call.channels.status, call.channels.duration), ('completed', 9))
            mail = env['mail.mail'].search([('email_to', 'like', self.tag)])
            self.assertEqual((len(mail), mail.state), (1, 'outgoing'))
