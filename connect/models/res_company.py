# -*- coding: utf-8 -*-
import re
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

DEFAULT_AI_DISCLOSURE = (
    'This is an automated call from {company} using an AI voice agent. '
    'This call may be recorded.'
)
# The calling hours may not be set wider than this, in the callee's local time.
AI_WINDOW_BOUNDS = (8.0, 21.0)
# Weekday number (Monday is 0) to the company field that allows it.
AI_CALL_DAY_FIELDS = (
    'connect_ai_call_mon', 'connect_ai_call_tue', 'connect_ai_call_wed',
    'connect_ai_call_thu', 'connect_ai_call_fri', 'connect_ai_call_sat',
    'connect_ai_call_sun',
)


class ResCompany(models.Model):
    _inherit = 'res.company'

    connect_panel_recording = fields.Boolean(
        string='Record from the phone panel',
        default=False,
        help='Off by default. Lets people start recording a call from the phone '
             'panel. Turning this on needs consent wording and approval first. '
             'It does not change automatic recording settings.')
    connect_ai_disclosure_text = fields.Text(
        string='AI call disclosure', translate=True, required=True,
        default=DEFAULT_AI_DISCLOSURE,
        help='Said first on every call an AI voice agent places. {company} is replaced '
             'by the company name, which the text must contain.')
    connect_ai_disclose_inbound = fields.Boolean(
        string='Disclose on inbound AI calls', default=True,
        help='Also say the disclosure first when an AI voice agent answers a call.')
    connect_ai_call_start = fields.Float(
        string='AI calls from', default=9.0,
        help="Earliest time of day for an AI call, in the callee's local time. "
             'Not earlier than 08:00.')
    connect_ai_call_end = fields.Float(
        string='AI calls until', default=20.0,
        help="Latest time of day for an AI call, in the callee's local time. "
             'Not later than 21:00.')
    connect_ai_call_mon = fields.Boolean(string='Monday', default=True, help='AI calls may be placed on Mondays.')
    connect_ai_call_tue = fields.Boolean(string='Tuesday', default=True, help='AI calls may be placed on Tuesdays.')
    connect_ai_call_wed = fields.Boolean(string='Wednesday', default=True, help='AI calls may be placed on Wednesdays.')
    connect_ai_call_thu = fields.Boolean(string='Thursday', default=True, help='AI calls may be placed on Thursdays.')
    connect_ai_call_fri = fields.Boolean(string='Friday', default=True, help='AI calls may be placed on Fridays.')
    connect_ai_call_sat = fields.Boolean(string='Saturday', default=True, help='AI calls may be placed on Saturdays.')
    connect_ai_call_sun = fields.Boolean(string='Sunday', default=False, help='AI calls may be placed on Sundays.')

    @api.constrains('connect_ai_call_start', 'connect_ai_call_end')
    def _check_connect_ai_window(self):
        low, high = AI_WINDOW_BOUNDS
        for company in self:
            start, end = company.connect_ai_call_start, company.connect_ai_call_end
            if not (low <= start < end <= high):
                raise ValidationError(_('AI calling hours must fall between 08:00 and 21:00, '
                                        'and start before they end.'))

    @api.constrains(*AI_CALL_DAY_FIELDS)
    def _check_connect_ai_days(self):
        for company in self:
            if not any(company[name] for name in AI_CALL_DAY_FIELDS):
                raise ValidationError(_('Allow AI calls on at least one day, or turn the voice agent off.'))

    @api.constrains('connect_ai_disclosure_text', 'name')
    def _check_connect_ai_disclosure(self):
        for company in self:
            text = company._connect_ai_disclosure()
            if not text:
                raise ValidationError(_('The AI call disclosure cannot be empty.'))
            if company.name and company.name not in text:
                raise ValidationError(_('The AI call disclosure must name the company. '
                                        'Use {company} or write the name.'))

    def _connect_ai_disclosure(self):
        self.ensure_one()
        text = (self.connect_ai_disclosure_text or '').replace('{company}', self.name or '')
        # A control character makes the call markup unreadable, and the call would fail on it.
        return re.sub(r'\s*[\x00-\x1f]\s*', ' ', text).strip()

    def _connect_ai_window_holds(self, now_utc, zone):
        """Whether ``now_utc`` (naive UTC) is inside the calling hours in ``zone``."""
        self.ensure_one()
        local = now_utc.replace(tzinfo=ZoneInfo('UTC')).astimezone(ZoneInfo(zone))
        if not self[AI_CALL_DAY_FIELDS[local.weekday()]]:
            return False
        hour = local.hour + local.minute / 60.0 + local.second / 3600.0
        return self.connect_ai_call_start <= hour < self.connect_ai_call_end

    @api.model_create_multi
    def create(self, vals_list):
        companies = super().create(vals_list)
        self.env['connect.contact.gate'].sudo()._ensure_install_state(companies)
        return companies
