# -*- coding: utf-8 -*-

import logging

from odoo import fields, models

_logger = logging.getLogger(__name__)


class ConnectTask(models.Model):
    _inherit = 'connect.task'

    twilio_conversation_sid = fields.Char(
        index=True,
        help='Twilio Conversations SID for chat/sms tasks. Populated by '
             'the conversations webhook on incoming.',
    )

    def _twilio_deliver_callback_pin(self):
        """Call the caller back and speak their PIN."""
        self.ensure_one()
        from twilio.twiml.voice_response import VoiceResponse
        client = self.env['connect.settings'].get_client()
        from_rec = self.env['connect.twilio.outgoing_callerid'].sudo().search(
            [('is_default', '=', True)], limit=1)
        from_number = from_rec.number or False
        if not from_number:
            _logger.warning(
                '[phase4] event=callback_pin_no_from_number task_id=%s',
                self.id)
            return
        voice_response = VoiceResponse()
        ttl = self.queue_id.callback_pin_ttl_minutes or 60
        pin_spoken = ' '.join(list(self.callback_pin))
        # {pin_spoken} and {queue_id.callback_pin_ttl_minutes} are real
        # connect.task field paths (pin_spoken is a compute field), so the
        # seeded dynamic audio renders natively via play_on(record=task).
        self.queue_id._play_queue_prompt(
            voice_response,
            self.queue_id._prompt_audio('pin_delivery_voice_audio_id'), self,
            f'Your P. I. N. is {pin_spoken}. '
            f'This P. I. N. expires in {ttl} minutes.',
            seed_xmlid='audio_pin_delivery_voice')
        client.calls.create(
            to=self.callback_number,
            from_=from_number,
            twiml=str(voice_response),
        )
