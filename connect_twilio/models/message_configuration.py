# -*- coding: utf-8 -*-
from odoo import models, fields


class MessageConfiguration(models.Model):
    _name = 'connect.twilio.message_configuration'
    _inherit = ['connect.message.configuration.mixin']
    _description = 'Message Handling Configuration'
    _rec_name = 'number'

    number = fields.Many2one('connect.twilio.number', required=True,
        help='Number whose incoming messages this configuration handles.')
