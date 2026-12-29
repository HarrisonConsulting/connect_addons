# -*- coding: utf-8 -*-

import logging
from datetime import timedelta

from odoo import fields, models, api
from odoo.exceptions import AccessError, LockError, UserError, ValidationError

from odoo.addons.connect.models.channel import CALL_END_STATUSES
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.cron import wake_cron
from odoo.addons.connect.tools.job import job_transaction, run_item, write_result

logger = logging.getLogger(__name__)


class ParkSlot(models.Model):
    _name = 'connect.park_slot'
    _description = 'Call Park Slot'
    _order = 'name'

    name = fields.Integer(string='Slot', required=True, index=True,
                          help='Park slot number')
    call = fields.Many2one('connect.call', string='Parked Call', ondelete='set null',
                           help='The call currently parked in this slot')
    caller_channel_sid = fields.Char(string='Caller Channel SID', index=True,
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
    retrieve_leg_ref = fields.Char(string='Retrieve Leg', index=True, copy=False,
                                   help='Carrier reference of the leg ringing an agent to retrieve this call')
    retrieving_user = fields.Many2one('res.users', string='Ringing', copy=False,
                                      help='Agent being rung to retrieve this call')
    rang_back = fields.Boolean(string='Timed Out', copy=False,
                               help='The parked call timed out and the agent who parked it has been rung back')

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
            # The slot list is every agent's; the call may be another agent's.
            call = rec.call.sudo()
            if call:
                rec.caller_display = call.partner.name if call.partner else call.caller or 'Unknown'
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
    def park_call(self, payload):
        """Park the other party of a softphone call on a numbered slot.

        `payload` is `{provider, channel_sid, slot}`, `channel_sid` naming the
        user's own leg. The carrier moves the other party into the slot's room
        with hold music; the softphone then ends the user's leg. Any user can
        later pick up the call from this slot.
        """
        payload = payload or {}
        slot_number = int(payload.get('slot') or 0)
        provider = payload.get('provider')
        try:
            channel = self.env['connect.channel']._softphone_recording_channel(payload)
            channel._check_softphone_recording_active()
            self.env['connect.carrier'].carrier_require('park_call', provider)
            if not channel.call:
                raise UserError('This call is not in the call log yet.')
            leg_ref = channel._softphone_other_leg_ref(provider)
        except (UserError, AccessError) as e:
            return {'success': False, 'error': str(e)}

        slot = self.sudo().search([('name', '=', slot_number)], limit=1)
        if not slot:
            return {'success': False, 'error': f'There is no slot {slot_number}.'}
        try:
            slot.lock_for_update()
        except LockError:
            return {'success': False, 'error': f'Slot {slot_number} is busy, try again.'}
        if slot.call:
            return {'success': False, 'error': f'Slot {slot_number} is occupied'}

        try:
            # Record the slot before the carrier moves the leg: once it is
            # moved the caller sits in the room, and a slot pointing at it
            # must already exist whatever the carrier says next.
            slot.write({
                'call': channel.call.id,
                'caller_channel_sid': leg_ref,
                'conference_name': 'park-{}'.format(slot_number),
                'parked_by': self.env.uid,
                'parked_at': fields.Datetime.now(),
                'rang_back': False,
            })
            # A conflict in the database shows here, while the caller has not moved.
            self.env.flush_all()
            try:
                self.env['connect.carrier'].sudo()._carrier_call(
                    'park_call', provider, slot, leg_ref)
            except Exception:
                # Nothing moved, so the slot must not claim a caller.
                slot._clear_slot()
                raise
            self._log_if_park_is_rolled_back(slot, channel.call.id, leg_ref)

            logger.info('park_call: Call %s parked on slot %s by %s',
                        channel.call.id, slot_number, self.env.user.login)
            timeout = self.env['connect.settings'].sudo().get_param('park_timeout') or 0
            if timeout:
                wake_cron(self.env, 'connect_pbx.ir_cron_park_timeout',
                          slot.parked_at + timedelta(seconds=timeout))
            self.env['connect.settings'].connect_reload_view('connect.park_slot')
            return {'success': True, 'slot': slot_number}

        except UserError as e:
            logger.info('park_call: Refused to park call %s: %s', channel.call.id, e)
            return {'success': False, 'error': str(e)}
        except Exception as e:
            reraise_if_concurrency_retry(e)
            logger.exception('park_call: Failed to park call %s', channel.call.id)
            return {'success': False, 'error': str(e)}

    def _log_if_park_is_rolled_back(self, slot, call_id, leg_ref):
        """A rollback empties the slot but cannot move the caller back out of
        the room, so name the room while it is known."""
        room = slot.conference_name
        self.env.cr.postrollback.add(lambda: logger.error(
            'park_call: rolled back after leg %s of call %s moved into room %s; '
            'the caller waits there and no slot shows them', leg_ref, call_id, room))

    @api.model
    def unpark_call(self, slot_number):
        """Pick up a parked call from a slot.

        Rings the current user into the slot's room. The slot stays occupied
        until that leg is answered.
        """
        slot_number = int(slot_number)
        slot = self.sudo().search([('name', '=', slot_number)], limit=1)
        try:
            slot.lock_for_update()
        except LockError:
            return {'success': False, 'error': f'Slot {slot_number} is busy, try again.'}
        if not slot.call:
            return {'success': False, 'error': f'Slot {slot_number} is empty'}

        current_user = self.env.user.connect_user
        if not current_user:
            return {'success': False, 'error': 'User not configured for telephony'}

        Carrier = self.env['connect.carrier'].sudo()
        try:
            provider = slot._carrier_provider()
            if slot.retrieve_leg_ref:
                # A lost status callback leaves the slot ringing nobody.
                ended = (
                    Carrier.carrier_capabilities(provider).get('leg_state')
                    and Carrier._carrier_call(
                        'leg_state', provider, slot.retrieve_leg_ref) is not None)
                if not ended:
                    return {'success': False, 'error': f'Slot {slot_number} is ringing {slot.retrieving_user.name}.'}
            leg = Carrier._carrier_call(
                'retrieve_call', provider, slot, current_user.sudo(), None)
            slot.write({'retrieve_leg_ref': leg, 'retrieving_user': self.env.uid})
            logger.info('unpark_call: Slot %s is ringing %s (call %s)',
                        slot_number, self.env.user.login, slot.call.id)
            self.env['connect.settings'].connect_reload_view('connect.park_slot')
            return {'success': True, 'slot': slot_number}

        except Exception as e:
            reraise_if_concurrency_retry(e)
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
            'retrieve_leg_ref': False,
            'retrieving_user': False,
            'rang_back': False,
        })

    def _end_retrieve_leg(self):
        """Stop ringing the agent: the caller they would join is gone."""
        self.ensure_one()
        if not self.retrieve_leg_ref:
            return
        Carrier = self.env['connect.carrier'].sudo()
        try:
            provider = self._carrier_provider()
            if Carrier.carrier_capabilities(provider).get('end_leg'):
                Carrier._carrier_call('end_leg', provider, self.retrieve_leg_ref)
        except Exception as e:
            reraise_if_concurrency_retry(e)
            logger.warning('park_slot: could not end the retrieve leg %s of slot %s: %s',
                           self.retrieve_leg_ref, self.name, e)

    @api.model
    def _on_leg_status(self, sid, status):
        """Follow a carrier leg a slot names: the parked caller or the retrieving agent."""
        if not sid:
            return
        for slot in self.sudo().search([
                ('call', '!=', False), '|',
                ('caller_channel_sid', '=', sid), ('retrieve_leg_ref', '=', sid)]):
            if sid == slot.caller_channel_sid and status in CALL_END_STATUSES:
                slot._end_retrieve_leg()  # the parked caller hung up
                slot._clear_slot()
            elif sid == slot.retrieve_leg_ref and status == 'in-progress':
                slot._clear_slot()  # an agent picked it up
            elif sid == slot.retrieve_leg_ref and status in CALL_END_STATUSES:
                slot.write({'retrieve_leg_ref': False, 'retrieving_user': False})
            else:
                continue
            self.env['connect.settings'].connect_reload_view('connect.park_slot')

    def action_unpark(self):
        """Button action to pick up a parked call from the UI."""
        self.ensure_one()
        result = self.unpark_call(self.name)
        if not result.get('success'):
            raise UserError(result.get('error', 'Failed to pick up call'))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'message': f'Ringing you for slot {self.name}'},
        }

    def _claim_ring_back(self):
        """Mark the slot as rung back, so it is rung once. False when someone else has it."""
        slot = self.try_lock_for_update()
        if not slot.call or slot.retrieve_leg_ref or slot.rang_back:
            return False
        slot.rang_back = True
        return True

    def _ring_back(self):
        """Ring the agent who parked this call. The slot is not locked while the carrier is asked."""
        self.ensure_one()
        if not write_result(self.env, self._claim_ring_back):
            return
        call, parker = self.call, self.parked_by
        logger.info('check_park_timeouts: Slot %s timed out (parked by %s, call %s)',
                    self.name, parker.login if parker else 'unknown', call.id)
        if not (parker and parker.connect_user):
            logger.warning('check_park_timeouts: Nobody to ring back for slot %s', self.name)
            return
        Carrier = self.env['connect.carrier'].sudo()
        try:
            provider = self._carrier_provider()
            leg = Carrier._carrier_call(
                'retrieve_call', provider, self, parker.connect_user, None,
                announce=f'Parked call on slot {self.name} has timed out.')
        except Exception:
            logger.exception('check_park_timeouts: Failed to ring back %s for slot %s',
                             parker.login, self.name)
            return

        def store():
            if self.call != call or self.retrieve_leg_ref:
                return False
            self.write({'retrieve_leg_ref': leg, 'retrieving_user': parker.id})
            return True

        if write_result(self.env, store):
            logger.info('check_park_timeouts: Ring-back sent to %s for slot %s', parker.login, self.name)
        elif Carrier.carrier_capabilities(provider).get('end_leg'):
            # The caller left while the agent was being called.
            Carrier._carrier_call('end_leg', provider, leg)

    @api.model
    def check_park_timeouts(self):
        """Cron job: ring back, once, the agent who parked a call past the timeout.

        The slot stays occupied while the caller waits, answered or not.
        """
        self.check_access('write')
        timeout = self.env['connect.settings'].sudo().get_param('park_timeout') or 0
        if not timeout:
            return

        cutoff = fields.Datetime.now() - timedelta(seconds=timeout)
        timed_out = self.sudo().search([
            ('call', '!=', False),
            ('parked_at', '<=', cutoff),
            ('rang_back', '=', False),
            ('retrieve_leg_ref', '=', False),
        ])

        if not timed_out:
            return

        def failed(error):
            logger.warning('check_park_timeouts: a ring-back did not finish (%s)', type(error).__name__)

        with job_transaction(self.env):
            for slot in timed_out:
                run_item(self.env, slot._ring_back, failed)

        # Notify all connect users of the change
        self.env['connect.settings'].connect_reload_view('connect.park_slot')

    @api.model
    def get_park_slots(self):
        """Every slot for the softphone, as display strings."""
        self.check_access('read')
        return [{
            'slot': s.name,
            'occupied': bool(s.call),
            'caller': s.caller_display or '',
            'parked_by': s.parked_by.name or '',
            'parked_at': s.parked_at.isoformat() if s.call and s.parked_at else '',
            'park_duration': s.park_duration,
            'ringing': s.retrieving_user.name or '',
            'timed_out': bool(s.call) and s.rang_back,
        } for s in self.sudo().search([], order='name')]
