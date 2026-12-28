# -*- coding: utf-8 -*-

from odoo import api, models


class ConnectChannel(models.Model):
    _inherit = 'connect.channel'

    @api.model
    def softphone_capabilities(self, provider):
        caps = super().softphone_capabilities(provider)
        carrier = self.env['connect.carrier'].carrier_capabilities(provider)
        caps['park'] = bool(carrier.get('park_call') and carrier.get('retrieve_call'))
        return caps

    @api.model
    def process_channel_event(self, params):
        channel = super().process_channel_event(params)
        self.env['connect.park_slot']._on_leg_status(params.get('sid'), params.get('status'))
        return channel
