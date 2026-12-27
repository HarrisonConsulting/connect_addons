# -*- coding: utf-8 -*-
"""Harrison extras on the Connect settings singleton.

Provider-agnostic fields the NG ledger does not declare. Twilio credentials
live on connect_twilio; audio/park/voicemail fields live on connect_pbx.
"""

from odoo import api, fields, models


class Settings(models.Model):
    _inherit = 'connect.settings'

    @api.model
    def _get_client_credentials(self):
        """Account SID and secret of the selected provider; each provider module supplies its own."""
        return False, False

    @api.model
    def _provider_log_context(self):
        """Name the selected provider and a shortened account SID, never the secret."""
        account_sid, _secret = self.sudo()._get_client_credentials()
        return 'provider=%s account=%s' % (
            self.sudo().get_param('rest_provider') or 'unconfigured',
            '%s…' % account_sid[:8] if account_sid else 'unset',
        )

    def _compute_provider_can_delete_media(self):
        can_delete = self._provider_can_delete_media()
        for rec in self:
            rec.provider_can_delete_media = can_delete

    record_all_calls = fields.Boolean(
        default=True,
        string='Record all calls',
        help='Record every phone call from the moment it is answered. '
             'A stop during the call keeps the rest of that call silent.',
    )
    card_guard = fields.Boolean(
        default=True,
        string='Remove card data from recordings',
        help='Find card numbers, expiry dates and security codes in transcripts, '
             'replace them in the transcript and summary, and silence them in the '
             'stored audio. Pause and Stop marks still apply.',
    )
    card_guard_scan_all = fields.Boolean(
        default=True,
        string='Scan every recording for card data',
        help='Transcribe every recording to look for card data, even when call '
             'transcripts are off. The transcript is used only to find card data '
             'and is not kept unless call transcripts are on. Recordings are sent '
             'to the transcription provider for this.',
    )
    redaction_fill = fields.Selection(
        [('tone', 'Tone'), ('silence', 'Silence')],
        default='tone',
        required=True,
        string='Removed audio sounds like',
        help='What replaces a removed stretch of audio. A tone tells a listener '
             'something was removed; silence leaves a gap.',
    )
    # Provider modules add their key via selection_add. Empty when none is
    # installed, so Connect does not require a carrier.
    rest_provider = fields.Selection(
        selection=[],
        string='Telephony Provider',
        help='REST API provider used for calls, numbers and SIP.',
    )
    rest_api_host = fields.Char(
        string='REST API Host',
        help='Hostname of the provider\'s REST API. Leave empty for the provider\'s default.',
    )
    sip_domain_suffix = fields.Char(
        string='SIP Domain Suffix',
        help='Suffix for SIP domain hostnames. Leave empty for the provider\'s default.',
    )
    default_hold_music_url = fields.Char(
        string='Default Hold Music URL',
        help='Audio URL for conference hold and call park wait music.',
    )
    webrtc_provider = fields.Selection(
        [('disabled', 'Disabled (SIP phones only)')],
        default='disabled',
        required=True,
        string='Browser Phone',
        help='Offers an in-Odoo softphone. Disabled keeps SIP phones only. '
             'A provider module adds its own browser phone.',
    )
    openai_base_url = fields.Char(
        string='OpenAI Base URL',
        help='Custom base URL for an OpenAI-compatible API. Leave empty for default.',
    )
    recording_storage = fields.Selection(
        [('odoo_filestore', 'Odoo Filestore')],
        default='odoo_filestore',
        required=True,
        string='Recording Storage',
        help='Where to store call recordings and voicemails.',
    )
    delete_provider_recording = fields.Boolean(
        default=True,
        string='Delete recordings from the carrier after archiving',
        help='Once a recording is stored in our archive and reads back intact, '
             'delete it at the carrier. A recording whose archive cannot be '
             'verified stays at the carrier and shows why on the recording.',
    )
    delete_provider_media = fields.Boolean(
        default=True,
        string='Delete message media from the carrier after archiving',
        help='Once a message attachment is stored in our archive and reads back '
             'intact, delete it at the carrier. Media that cannot be verified '
             'stays at the carrier and shows why on the message.',
    )
    provider_can_delete_media = fields.Boolean(
        compute='_compute_provider_can_delete_media',
        help='True when an installed provider can delete message media at its carrier.',
    )
    enable_whatsapp = fields.Boolean(
        default=True,
        string='Enable WhatsApp',
        help='Show WhatsApp menus and action buttons.',
    )
    default_country_code = fields.Char(
        string='Default Country Code',
        help='ISO country code assumed when dialing numbers without a country code.',
    )
