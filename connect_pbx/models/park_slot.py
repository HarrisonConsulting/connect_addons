# -*- coding: utf-8 -*-

import logging
from datetime import timedelta

from odoo import fields, models, api
from odoo.exceptions import UserError, ValidationError

from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.cron import wake_cron

logger = logging.getLogger(__name__)


class ParkSlot(models.Model):
    _name = 'connect.park_slot'
    _description = 'Call Park Slot'
    _order = 'name'

    name = fields.Integer(string='Slot', required=True, index=True,
                          help='Park slot number')
    call = fields.Many2one('connect.call', string='Parked Call', ondelete='set null',
                           help='The call currently parked in this slot')
    caller_channel_sid = fields.Char(string='Caller Channel SID',
                                     help='Carrier reference of the parked caller leg')
    conference_name = fields.Char(string='Conference Name',
                                  help='Name of the room the parked caller waits in')
    conference_sid = fields.Char(string='Conference SID',
                                 help='Carrier reference of the room the parked caller waits in')
    parked_by = fields.Many2one('res.users', string='Parked By',
                                help='User who parked the call')
    parked_at = fields.Datetime(string='Parked At', default=fields.Datetime.now,
                                help='When the call was parked')
    is_occupied = fields.Boolean(string='Occupied', compute='_compute_is_occupied', store=True,
                                 help='Whether this slot currently has a parked call')
    caller_display = fields.Char(string='Caller', compute='_compute_caller_display',
                                 help='Display name of the parked caller')
    park_duration = fields.Integer(string='Duration (s)', compute='_compute_park_duration',
                                   help='How long the call has been parked in seconds')

    _name_unique = models.Constraint(
        'unique(name)',
        'Park slot number must be unique',
    )

    @api.constrains('name')
    def _check_slot_number(self):
        for rec in self:
            max_slots = self.env['connect.settings'].sudo().get_param('park_slot_count') or 9
            if rec.name < 1 or rec.name > max_slots:
                raise ValidationError(
                    f'Slot number must be between 1 and {max_slots}'
                )

    @api.depends('call')
    def _compute_is_occupied(self):
        for rec in self:
            rec.is_occupied = bool(rec.call)

    def _compute_caller_display(self):
        for rec in self:
            if rec.call:
                rec.caller_display = rec.call.partner.name if rec.call.partner else rec.call.caller or 'Unknown'
            else:
                rec.caller_display = ''

    def _compute_park_duration(self):
        now = fields.Datetime.now()
        for rec in self:
            if rec.is_occupied and rec.parked_at:
                delta = now - rec.parked_at
                rec.park_duration = int(delta.total_seconds())
            else:
                rec.park_duration = 0

    @api.model
    def sync_slots(self):
        """Create or remove slots to match the configured park_slot_count."""
        count = self.env['connect.settings'].sudo().get_param('park_slot_count') or 9
        count = max(1, min(99, count))
        existing = self.search([])
        existing_numbers = {s.name for s in existing}

        # Create missing slots
        to_create = []
        for i in range(1, count + 1):
            if i not in existing_numbers:
                to_create.append({'name': i})
        if to_create:
            self.create(to_create)

        # Remove excess empty slots (only those beyond the new count)
        excess = existing.filtered(lambda s: s.name > count and not s.call)
        if excess:
            excess.unlink()

        return True

    @api.model
    def init(self):
        """Ensure default park slots exist on module install/update."""
        super().init()
        # Use raw SQL check to avoid issues during module install
        self.env.cr.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'connect_park_slot'"
        )
        if self.env.cr.fetchone()[0]:
            # sync_slots reads connect.settings, whose audio columns this
            # module adds. The savepoint keeps a failed read from aborting the
            # surrounding install transaction.
            try:
                with self.env.cr.savepoint():
                    self.sync_slots()
            except Exception as e:
                logger.warning('park_slot init: could not sync slots: %s', e)

    def _carrier_provider(self):
        """The carrier holding this slot's call: the carrier of the call's
        tool, else the only installed carrier that parks calls, else the
        Telephony Provider setting."""
        self.ensure_one()
        Carrier = self.env['connect.carrier']
        providers = Carrier.carrier_providers()
        tool = self.call and self.call.sudo()._widget_tool()
        if tool and tool.adapter in providers:
            return tool.adapter
        parking = [provider for provider in providers
                   if Carrier.carrier_capabilities(provider).get('park_call')]
        if len(parking) == 1:
            return parking[0]
        return self.env['connect.settings'].sudo().get_param('rest_provider')

    def _hold_music_url(self):
        """The media URL a parked caller hears: the Park Hold Music audio,
        else the Default Hold Music URL a holding queue caller also falls
        back to, else None for the carrier's own. The carrier fetches it
        with GET."""
        settings = self.env['connect.settings'].sudo()
        hold_audio = settings.get_param('park_hold_music_audio_id')
        url = None
        if hold_audio:
            # A spoken audio has no media URL, so it cannot loop as hold
            # music. Audio that fails to render falls back the same way, so
            # the music never stops a call from parking.
            try:
                with self.env.cr.savepoint():
                    url = hold_audio.get_play_url()
            except Exception as exc:
                reraise_if_concurrency_retry(exc)
                logger.exception('park: hold music audio %s could not be rendered',
                                 hold_audio.id)
        return url or settings.get_param('default_hold_music_url') or None

    def _park_announcement(self):
        """What the caller hears as they are parked, or None."""
        self.ensure_one()
        if self.env['connect.settings'].sudo().get_param('park_announcement_enabled'):
            return f'Your call has been parked at slot {self.name}.'
        return None

    @api.model
    def park_call(self, call_sid, slot_number):
        """Park the current call on a numbered slot.

        Moves the remote party into the slot's room with hold music, after
        which the user's own leg ends. Any user can later pick up the call
        from this slot.
        """
        slot_number = int(slot_number)
        call, user_channel, other_channel = self.env['connect.call']._find_call_channels(call_sid)
        if not call:
            return {'success': False, 'error': 'Call not found'}
        if not user_channel or not other_channel:
            return {'success': False, 'error': 'Cannot identify call parties'}

        existing = self.search([('name', '=', slot_number), ('call', '!=', False)], limit=1)
        if existing:
            return {'success': False, 'error': f'Slot {slot_number} is occupied'}

        try:
            # Record the slot before the carrier moves the leg: once it is
            # moved the caller sits in the room, and a slot pointing at it
            # must already exist whatever the carrier says next.
            slot = self.search([('name', '=', slot_number)], limit=1)
            if not slot:
                slot = self.create({'name': slot_number})
            slot.write({
                'call': call.id,
                'caller_channel_sid': other_channel.sid,
                'conference_name': 'park-{}'.format(slot_number),
                'parked_by': self.env.user.id,
                'parked_at': fields.Datetime.now(),
            })
            try:
                self.env['connect.carrier']._carrier_call(
                    'park_call', slot._carrier_provider(), slot, other_channel.sid)
            except Exception:
                # Nothing moved, so the slot must not claim a caller.
                slot._clear_slot()
                raise

            logger.info('park_call: Call %s parked on slot %s by %s',
                        call.id, slot_number, self.env.user.login)
            timeout = self.env['connect.settings'].sudo().get_param('park_timeout') or 0
            if timeout:
                wake_cron(self.env, 'connect_pbx.ir_cron_park_timeout',
                          slot.parked_at + timedelta(seconds=timeout))
            self.env['connect.settings'].connect_reload_view('connect.park_slot')
            return {'success': True, 'slot': slot_number}

        except Exception as e:
            logger.exception('park_call: Failed to park call %s', call.id)
            return {'success': False, 'error': str(e)}

    @api.model
    def unpark_call(self, slot_number):
        """Pick up a parked call from a slot.

        Rings the current user into the slot's room, reconnecting them with
        the parked caller.
        """
        slot_number = int(slot_number)
        slot = self.search([('name', '=', slot_number), ('call', '!=', False)], limit=1)
        if not slot:
            return {'success': False, 'error': f'Slot {slot_number} is empty'}

        current_user = self.env.user.connect_user
        if not current_user:
            return {'success': False, 'error': 'User not configured for telephony'}

        try:
            self.env['connect.carrier']._carrier_call(
                'retrieve_call', slot._carrier_provider(), slot, current_user, None)
            call_id = slot.call.id
            slot.write({
                'call': False,
                'caller_channel_sid': False,
                'conference_name': False,
                'conference_sid': False,
            })
            logger.info('unpark_call: Slot %s picked up by %s (call %s)',
                        slot_number, self.env.user.login, call_id)
            self.env['connect.settings'].connect_reload_view('connect.park_slot')
            return {'success': True}

        except Exception as e:
            logger.exception('unpark_call: Failed to unpark slot %s', slot_number)
            return {'success': False, 'error': str(e)}

    def _clear_slot(self):
        """Clear a park slot, resetting all call-related fields."""
        self.ensure_one()
        self.write({
            'call': False,
            'caller_channel_sid': False,
            'conference_name': False,
            'conference_sid': False,
            'parked_by': False,
            'parked_at': False,
        })

    def action_unpark(self):
        """Button action to pick up a parked call from the UI."""
        self.ensure_one()
        result = self.unpark_call(self.name)
        if not result.get('success'):
            raise UserError(result.get('error', 'Failed to pick up call'))

    @api.model
    def check_park_timeouts(self):
        """Cron job: check for parked calls that have exceeded the timeout.

        For each timed-out slot:
        1. Attempt to ring back the user who parked the call
        2. If that fails, clear the slot (caller remains in conference)
        """
        timeout = self.env['connect.settings'].sudo().get_param('park_timeout') or 0
        if not timeout:
            return

        cutoff = fields.Datetime.now() - timedelta(seconds=timeout)
        timed_out = self.search([
            ('call', '!=', False),
            ('parked_at', '<=', cutoff),
        ])

        if not timed_out:
            return

        for slot in timed_out:
            logger.info('check_park_timeouts: Slot %s timed out (parked by %s, call %s)',
                        slot.name, slot.parked_by.login if slot.parked_by else 'unknown',
                        slot.call.id)
            parker = slot.parked_by
            if parker and parker.connect_user:
                try:
                    self.env['connect.carrier']._carrier_call(
                        'retrieve_call', slot._carrier_provider(), slot,
                        parker.connect_user, None,
                        announce=f'Parked call on slot {slot.name} has timed out.')
                    logger.info('check_park_timeouts: Ring-back sent to %s for slot %s',
                                parker.login, slot.name)
                except Exception:
                    logger.exception(
                        'check_park_timeouts: Failed to ring back %s for slot %s',
                        parker.login, slot.name)
            # The ring-back is a new leg, so the slot is cleared either way.
            slot._clear_slot()

        # Notify all connect users of the change
        self.env['connect.settings'].connect_reload_view('connect.park_slot')

    @api.model
    def get_parked_calls(self):
        """Get list of all parked calls for UI display."""
        slots = self.search([('call', '!=', False)])
        return [{
            'slot': s.name,
            'caller': s.caller_display,
            'parked_by': s.parked_by.name if s.parked_by else '',
            'parked_at': s.parked_at.isoformat() if s.parked_at else '',
            'call_id': s.call.id,
            'park_duration': s.park_duration,
        } for s in slots]
