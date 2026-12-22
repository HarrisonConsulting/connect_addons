# -*- coding: utf-8 -*-

import logging
import re
from urllib.parse import urljoin
from odoo import fields, models, api, release
from odoo.exceptions import ValidationError
from odoo.addons.connect.models.settings import debug, format_connect_response

logger = logging.getLogger(__name__)


class ScheduledCall(models.Model):
    _name = 'connect.scheduled_call'
    _description = 'Scheduled Call'

    partner = fields.Many2one('res.partner', help='Contact to call.')
    calling_user = fields.Many2one('res.users', help='User who will place the call.')
    calling_pbx_user = fields.Many2one('connect.user', help='Phone user who will place the call.')

