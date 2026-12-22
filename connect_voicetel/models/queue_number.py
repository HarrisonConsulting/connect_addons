# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from .carrier import PROVIDER

_logger = logging.getLogger(__name__)

QUEUE_REFUSED = ('<?xml version="1.0" encoding="UTF-8"?><Response>'
                 '<Say>Sorry, this line cannot take queued calls right now. '
                 'Goodbye.</Say><Hangup/></Response>')


class Number(models.Model):
    _name = 'connect.voicetel.number'
    _inherit = ['connect.voicetel.number', 'connect.queue.routable']

    destination = fields.Selection(
        selection_add=[('queue', 'Queue')],
        ondelete={'queue': 'set null'},
    )

    @api.private
    def render(self, request=None, params=None):
        self.ensure_one()
        if self.destination == 'queue' and self.queue:
            return self._voicetel_render_queue(request or {})
        return super().render(request=request, params=params)

    def _voicetel_render_queue(self, request):
        """Admit the caller to this number's queue and park them in its room."""
        Carrier = self.env['connect.carrier']
        event = Carrier.carrier_event(PROVIDER, request, kind='inbound')
        try:
            program = self._route_to_queue(PROVIDER, event)
        except UserError as exc:
            _logger.warning(
                '[queue] event=voicetel_queue_refused number=%s queue_id=%s '
                'reason=%s', self.phone_number, self.queue.id, exc)
            return QUEUE_REFUSED
        body, _mimetype = Carrier.carrier_render(PROVIDER, program)
        return body
