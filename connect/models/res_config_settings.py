# -*- coding: utf-8 -*-
"""Connect on the standard settings screen.

The settings view uses priority 1000 so this app is last in the side
panel. Community modules are module_* checkboxes: saving installs them.
Enterprise modules use the same checkbox.
"""
from odoo import api, fields, models

# Settings-screen checkboxes backed by connect.settings, the record the call
# code reads. They are not config parameters: the screen must load the live
# value, or saving any app's settings writes False over it.
CONNECT_SETTINGS_FIELDS = {
    'connect_record_all_calls': 'record_all_calls',
    'connect_transcript_calls': 'transcript_calls',
    'connect_card_guard': 'card_guard',
    'connect_card_guard_scan_all': 'card_guard_scan_all',
    'connect_redaction_fill': 'redaction_fill',
    'connect_proxy_recordings': 'proxy_recordings',
    'connect_debug_mode': 'debug_mode',
}


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    connect_panel_recording = fields.Boolean(
        related='company_id.connect_panel_recording',
        readonly=False,
        help='Off by default. Lets people start recording a call from the phone '
             'panel. Turning this on needs consent wording and approval first. '
             'It does not change automatic recording settings.')
    connect_ai_disclosure_text = fields.Text(
        related='company_id.connect_ai_disclosure_text', readonly=False,
        help='Said first on every call an AI voice agent places. {company} is replaced '
             'by the company name, which the text must contain.')
    connect_ai_disclose_inbound = fields.Boolean(
        related='company_id.connect_ai_disclose_inbound', readonly=False,
        help='Also say the disclosure first when an AI voice agent answers a call.')
    connect_ai_call_start = fields.Float(
        related='company_id.connect_ai_call_start', readonly=False,
        help="Earliest time of day for an AI call, in the callee's local time. Not earlier than 08:00.")
    connect_ai_call_end = fields.Float(
        related='company_id.connect_ai_call_end', readonly=False,
        help="Latest time of day for an AI call, in the callee's local time. Not later than 21:00.")
    connect_ai_call_mon = fields.Boolean(
        related='company_id.connect_ai_call_mon', readonly=False,
        help='AI calls may be placed on Mondays.')
    connect_ai_call_tue = fields.Boolean(
        related='company_id.connect_ai_call_tue', readonly=False,
        help='AI calls may be placed on Tuesdays.')
    connect_ai_call_wed = fields.Boolean(
        related='company_id.connect_ai_call_wed', readonly=False,
        help='AI calls may be placed on Wednesdays.')
    connect_ai_call_thu = fields.Boolean(
        related='company_id.connect_ai_call_thu', readonly=False,
        help='AI calls may be placed on Thursdays.')
    connect_ai_call_fri = fields.Boolean(
        related='company_id.connect_ai_call_fri', readonly=False,
        help='AI calls may be placed on Fridays.')
    connect_ai_call_sat = fields.Boolean(
        related='company_id.connect_ai_call_sat', readonly=False,
        help='AI calls may be placed on Saturdays.')
    connect_ai_call_sun = fields.Boolean(
        related='company_id.connect_ai_call_sun', readonly=False,
        help='AI calls may be placed on Sundays.')
    module_connect_twilio = fields.Boolean(string='Twilio')
    module_connect_voicetel = fields.Boolean(
        string='VoiceTel',
        help='Requires the separately supplied private certification adapter. '
             'See the repository incubation notice for availability.')
    module_connect_byoc = fields.Boolean(string='Bring your own carrier')
    module_connect_pbx = fields.Boolean(string='Audio, voicemail and parking')
    module_connect_sms = fields.Boolean(string='SMS bridge')
    module_connect_crm = fields.Boolean(string='CRM')
    module_connect_website = fields.Boolean(string='Website')
    module_connect_helpdesk = fields.Boolean(string='Helpdesk')
    module_connect_stripe = fields.Boolean(string='Stripe')
    module_connect_s3 = fields.Boolean(string='S3 recording storage')
    module_connect_elevenlabs = fields.Boolean(string='ElevenLabs')
    module_connect_elevenlabs_knowledge = fields.Boolean(string='ElevenLabs knowledge')
    module_connect_elevenlabs_sale = fields.Boolean(string='ElevenLabs sale')
    module_connect_elevenlabs_helpdesk = fields.Boolean(string='ElevenLabs helpdesk')

    module_connect_enterprise = fields.Boolean(string='Connect EE')
    module_connect_portal = fields.Boolean(string='Portal')
    module_connect_ai = fields.Boolean(string='AI queries')
    module_connect_stripe_enterprise = fields.Boolean(string='Stripe EE')
    module_connect_textable = fields.Boolean(
        string='Textable',
        help='Text messages through Textable.')
    module_connect_notifications = fields.Boolean(
        string='Notification texts',
        help='Sends each user who asks for them their notifications and reminders as text messages.')

    connect_record_all_calls = fields.Boolean(
        string='Record all calls',
        help='Record every call from answer. A stop during the call keeps '
             'the rest of that call silent.',
    )
    connect_transcript_calls = fields.Boolean(
        string='Transcribe calls',
    )
    connect_card_guard = fields.Boolean(
        string='Remove card data from recordings',
        help='Find card numbers, expiry dates and security codes in transcripts, '
             'replace them in the transcript and summary, and silence them in the '
             'stored audio. Pause and Stop marks still apply.',
    )
    connect_card_guard_scan_all = fields.Boolean(
        string='Scan every recording for card data',
        help='Transcribe every recording to look for card data, even when call '
             'transcripts are off. The transcript is used only to find card data '
             'and is not kept unless call transcripts are on. Recordings are sent '
             'to the transcription provider for this.',
    )
    connect_redaction_fill = fields.Selection(
        [('tone', 'Tone'), ('silence', 'Silence')],
        string='Removed audio sounds like',
        default='tone',
        required=True,
        help='What replaces a removed stretch of audio. A tone tells a listener '
             'something was removed; silence leaves a gap.',
    )
    connect_proxy_recordings = fields.Boolean(
        string='Proxy recordings',
        help='Re-stream recordings using Odoo user authentication.',
    )
    connect_debug_mode = fields.Boolean(
        string='Debug logging',
    )

    def set_values(self):
        super().set_values()
        Settings = self.env['connect.settings'].sudo()
        for source, target in CONNECT_SETTINGS_FIELDS.items():
            Settings.set_param(target, self[source])

    @api.model
    def get_values(self):
        res = super().get_values()
        Settings = self.env['connect.settings'].sudo()
        for source, target in CONNECT_SETTINGS_FIELDS.items():
            value = Settings.get_param(target)
            res[source] = value if self._fields[source].type == 'selection' else bool(value)
        return res
