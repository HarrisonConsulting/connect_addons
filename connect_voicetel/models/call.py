# -*- coding: utf-8 -*-
import json
import logging
import time
from datetime import timedelta

from odoo import fields, models, api

from .voiceml_response import VoiceResponse

from odoo.addons.connect.models.settings import debug
from odoo.addons.connect.models.call import CALL_END_STATUSES
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.job import job_transaction, run_item, write_result

logger = logging.getLogger(__name__)

IGNORE_ERROR_CODES = ['32009']


class Call(models.Model):
    _inherit = 'connect.call'

    @api.model
    @api.private
    def on_voicetel_call_action(self, params):
        debug(self, 'On call action: %s' % params)
        response = VoiceResponse()
        response.hangup()
        return response.to_xml()

    voicetel_call_sid = fields.Char(
        string='VoiceML Call SID', readonly=True,
        help='VoiceML CallSid for fetching price information'
    )
    voicetel_price = fields.Float(
        string='VoiceTel Call Price', readonly=True, digits=(10, 3),
        help='What VoiceTel charged for this call, in the currency beside it.'
    )
    voicetel_price_unit = fields.Char(
        string='VoiceTel Price Unit', readonly=True,
        help='The currency unit for call price (e.g., USD)'
    )
    voicetel_is_price_fetched = fields.Boolean(
        string='VoiceTel Price Fetched', default=False, readonly=True,
        help='Indicates if the call price has been fetched from the VoiceML API'
    )
    voicetel_price_checked_at = fields.Datetime(
        string='VoiceTel Price Checked', readonly=True, copy=False,
        help='When the VoiceML API was last asked for the price of this call.'
    )

    def _widget_tool_claim(self):
        """A row with a voicetel_call_sid was on VoiceTel: the reader's first VoiceTel row."""
        self.ensure_one()
        if not self.voicetel_call_sid:
            return super()._widget_tool_claim()
        connect_user = self.env.user.connect_user
        if not connect_user:
            return self.env['connect.tool']
        return connect_user.ordered_tools('voice').filtered(
            lambda row: row.tool_id.adapter == 'voicetel')[:1].tool_id

    def _widget_gone_line_key(self):
        """A row with a voicetel_call_sid was on VoiceTel, whoever is reading it now."""
        self.ensure_one()
        return 'voicetel' if self.voicetel_call_sid else super()._widget_gone_line_key()

    @api.model
    @api.private
    def on_voicetel_call_status(self, params):
        """VoiceML webhook adapter: map params, delegate to core."""
        self = self.sudo()
        channel = self.env['connect.channel'].on_voicetel_call_status(params)
        if not channel:
            logger.error('No channel returned from on_voicetel_call_status!')
            return False

        error_data = None
        # The fallback voice URL fetch carries ErrorCode 11200/12100 with
        # ErrorUrl naming the failed primary fetch: a routing detail, not a
        # call failure.
        if params.get('ErrorUrl'):
            pass
        elif (params.get('ErrorCode')
                and params.get('ErrorCode') not in IGNORE_ERROR_CODES):
            error_data = {
                'error_code': params.get('ErrorCode'),
                'error_message': params.get('ErrorMessage'),
            }

        # A new call knows its line, for a person with two or more.
        tool = self.env['connect.tool']._voicetel_system()
        calls = self.with_context(connect_tool_id=tool.id) if tool else self
        call_id = calls.process_call_event(channel, error_data)

        # Desktop notification for incoming calls to a SIP device.
        if (channel.call
                and channel.call.direction == 'incoming'
                and params.get('CallStatus') == 'initiated'
                and str(params.get('To') or '').startswith('sip:')):
            channel.voicetel_notify()

        if params.get('CallStatus') in CALL_END_STATUSES:
            if self.env['connect.settings'].sudo().get_param(
                'voicetel_fetch_call_prices'
            ):
                self.voicetel_save_call_price(channel.call, params)

        if error_data and channel.call:
            user = channel.caller_user or channel.call.caller_user
            if channel.call.direction == 'outgoing' and user:
                self.env['connect.settings'].connect_notify(
                    notify_uid=user.id,
                    title="Call Error",
                    message=params.get('ErrorMessage', ''),
                    warning=True,
                )

        return call_id

    @api.model
    @api.private
    def on_voicetel_vm_recording_status(self, params):
        debug(
            self.sudo(),
            'On voicemail recording status: %s' % json.dumps(params, indent=2),
        )
        url = self.env['connect.recording']._voicetel_media_url(
            params.get('RecordingUrl'))
        if not self.env['connect.settings'].sudo()._is_trusted_media_url(url):
            # Webhook input: an untrusted host would make the media proxy
            # fetch (and the voicemail player play) anything.
            logger.warning(
                'VoiceTel voicemail for %s refused: untrusted recording URL',
                params.get('CallSid'))
            return False
        channel = self.sudo().env['connect.channel'].search(
            [('sid', '=', params.get('CallSid'))]
        )
        call = channel.call
        if call:
            heard = call.voicemail_url == url
            duration = int(params.get('RecordingDuration') or 0)
            # VoiceML sends one report several times. A repeat leaves the call alone.
            if heard and call.voicemail_duration != duration:
                call.voicemail_duration = duration
            if not heard:
                call.write({'voicemail_url': url, 'voicemail_duration': duration})
                wanted = self.env['connect.settings'].sudo().get_param('voicetel_voicemail_announce')
                announce = bool(wanted and call.voicemail_duration)
                call._on_voicemail_arrival(params.get('RecordingSid'), announce=announce)
        return True

    @api.private
    def voicetel_save_call_price(self, call, params):
        """Mark the call for price fetching (processed by the cron job)."""
        try:
            call_sid = params.get('CallSid')
            if not call_sid:
                return
            call.write(
                {
                    'voicetel_call_sid': call_sid,
                    'voicetel_is_price_fetched': False,
                }
            )
        except Exception as e:
            reraise_if_concurrency_retry(e)
            logger.error('Error in voicetel_save_call_price: %s', e)

    def _voicetel_fetch_call_price(self, call, call_sid):
        """The price VoiceML holds for the call, as values to write, or False."""
        try:
            client = self.env['connect.settings'].get_voicetel_client()
            remote_call = client.calls.get(call_sid)
            if remote_call.price is not None and remote_call.price != '':
                try:
                    price_value = round(abs(float(remote_call.price)), 3)
                    price_unit = remote_call.price_unit or 'USD'
                    return {
                        'voicetel_price': price_value,
                        'voicetel_price_unit': price_unit,
                        'voicetel_is_price_fetched': True,
                    }
                except ValueError as e:
                    logger.error(
                        'Error converting call price %s to float: %s',
                        remote_call.price, e,
                    )
            else:
                debug(
                    self,
                    'Call price not yet available for {}'.format(call_sid),
                )
        except Exception as e:
            logger.error(
                'Error fetching call price from API for %s: %s', call_sid, e
            )
        return False

    @api.model
    def voicetel_fetch_call_prices_batch(self):
        """Cron job: fetch prices for finished calls that have none yet.

        A run reads at most 50 calls and stops after 30 seconds. Calls never
        asked about come first, newest first, then those asked about longest
        ago, so calls without a price cannot hold the batch.
        """
        if not self.env['connect.settings'].sudo().get_param(
            'voicetel_fetch_call_prices'
        ):
            return
        calls_to_fetch = self.search(
            [
                ('voicetel_is_price_fetched', '=', False),
                ('voicetel_call_sid', '!=', False),
                ('status', 'in', CALL_END_STATUSES),
                (
                    'create_date',
                    '>=',
                    fields.Datetime.now() - timedelta(days=30),
                ),
            ],
            order='voicetel_price_checked_at asc nulls first, id desc',
            limit=50,
        )
        deadline = time.monotonic() + 30

        def fetch(call):
            values = dict(
                self._voicetel_fetch_call_price(call, call.voicetel_call_sid) or {},
                voicetel_price_checked_at=fields.Datetime.now())
            write_result(self.env, lambda: call.exists().write(values))

        def failed(error):
            logger.error('Error storing a fetched call price: %s', error)

        with job_transaction(self.env):
            for call in calls_to_fetch:
                if time.monotonic() >= deadline:
                    break
                run_item(self.env, lambda: fetch(call), failed)
