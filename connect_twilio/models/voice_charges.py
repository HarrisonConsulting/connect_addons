"""Reconcile connectivity charges once per authenticated Twilio call leg."""

import logging
import re
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from time import monotonic

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.addons.connect.models.channel import CALL_END_STATUSES
from odoo.addons.connect.tools.cron import wake_cron
from odoo.addons.connect.tools.job import (
    end_failed_transaction, job_transaction, run_item, write_result)

from .twilio_api import request, require_admin, valid_sid

_logger = logging.getLogger(__name__)
ADMIN = 'connect.group_admin'
BATCH = 20
ATTEMPTS = 12
PRICING_FIELDS = frozenset({
    'call_sid', 'price', 'price_unit', 'price_currency', 'is_price_fetched',
    'twilio_price_state', 'twilio_connectivity_cost',
})
PRICE_INPUTS = {'sid', 'twilio_account_sid', 'call', 'status', 'twilio_log_deleted_at'}


class Channel(models.Model):
    _inherit = 'connect.channel'

    twilio_charge_state = fields.Selection([
        ('pending', 'Pending'), ('priced', 'Priced'), ('free', 'No charge'),
        ('unavailable', 'Unavailable'),
    ], 'Charge status', copy=False, readonly=True, groups=ADMIN)
    twilio_charge_amount = fields.Char('Reported price', copy=False, readonly=True, groups=ADMIN)
    twilio_charge_unit = fields.Char('Currency', copy=False, readonly=True, groups=ADMIN)
    twilio_charge_attempts = fields.Integer('Price checks', copy=False, readonly=True, groups=ADMIN)
    twilio_charge_checked = fields.Datetime('Last price check', copy=False, readonly=True, groups=ADMIN)
    twilio_charge_due = fields.Datetime('Next price check', copy=False, readonly=True, groups=ADMIN, index=True)

    @api.model_create_multi
    def create(self, vals_list):
        legs = super().create(vals_list)
        if any(vals.get('twilio_account_sid') for vals in vals_list):
            legs.sudo()._twilio_queue_charges()
        return legs

    def write(self, vals):
        if {'twilio_account_sid', 'sid', 'call'}.intersection(vals):
            for leg in self.sudo().filtered('twilio_charge_state'):
                if (vals.get('sid', leg.sid) != leg.sid
                        or vals.get('twilio_account_sid', leg.twilio_account_sid) != leg.twilio_account_sid
                        or vals.get('call', leg.call.id) != leg.call.id):
                    raise ValidationError('A Twilio charge cannot be reassigned to another call, leg or account.')
        result = super().write(vals)
        if PRICE_INPUTS.intersection(vals):
            self.sudo()._twilio_queue_charges()
        return result

    def _twilio_queue_charges(self):
        # Direct, conference and queue calls take different completion paths.
        # This also handles a terminal child which is linked to its parent later.
        candidates = self.filtered(lambda ch: ch.twilio_account_sid and ch.call and valid_sid(ch.sid, 'CA')
                                   and (ch.status in CALL_END_STATUSES or ch.call.twilio_price_state))
        if not candidates or not self.env['connect.settings'].get_param('fetch_call_prices'):
            return
        account = self.env['connect.settings'].get_param('account_sid')
        for call in candidates.filtered(lambda ch: ch.twilio_account_sid == account).call:
            if call.is_price_fetched and not call.twilio_price_state:
                continue  # Preserve prices saved by the single-SID implementation.
            call._twilio_prepare_charges()

    def _twilio_price_snapshot(self):
        self.ensure_one()
        row = request('call price', lambda: self.env['connect.settings'].get_client().calls(self.sid).fetch())
        self._twilio_validate_snapshot(row, self.sid)
        # Conference invites are independently originated.
        parent = self.parent_channel.sid or self.parent_sid or False
        if (row.parent_call_sid or False) != parent and (
                row.parent_call_sid or not self.twilio_room_id):
            raise UserError('Twilio returned a different parent for this call.')
        if row.status not in CALL_END_STATUSES:
            return {}
        raw = str(row.price) if row.price is not None else ''
        if raw and not re.fullmatch(r'[+-]?[0-9]{1,6}(?:\.[0-9]{1,14})?', raw):
            raise UserError('Invalid Twilio charge.')
        if row.status != 'completed':
            if raw and Decimal(raw):
                raise UserError('Unexpected charge for an unconnected call leg.')
            return {'twilio_charge_state': 'free'}
        if not raw:
            return {}
        if not isinstance(row.price_unit, str) or not re.fullmatch('[A-Z]{3}', row.price_unit):
            raise UserError('Missing or invalid charge currency.')
        return {'twilio_charge_state': 'priced', 'twilio_charge_amount': raw, 'twilio_charge_unit': row.price_unit}

    def _twilio_check_charge(self, now):
        self.ensure_one()
        if self.twilio_log_deleted_at:
            write_result(self.env, lambda: self._twilio_store_charge(
                {'twilio_charge_state': 'unavailable', 'twilio_charge_due': False}))
            return
        attempts = self.twilio_charge_attempts + 1
        try:
            values = self._twilio_price_snapshot()
        except UserError as exc:
            _logger.warning('Could not confirm price for channel %s (%s)', self.id, type(exc).__name__)
            values = {}
        due = False
        if not values:
            if attempts >= ATTEMPTS:
                values['twilio_charge_state'] = 'unavailable'
            else:
                due = now + timedelta(minutes=min(5 * 2 ** (attempts - 1), 360))
        values.update(twilio_charge_attempts=attempts, twilio_charge_checked=now, twilio_charge_due=due)
        write_result(self.env, lambda: self._twilio_store_charge(values))

    def _twilio_store_charge(self, values):
        """Store the charge of this leg and the total of its call together."""
        if not self.exists():
            return
        self.write(values)
        if values['twilio_charge_due']:
            wake_cron(self.env, 'connect_twilio.fetch_call_prices', values['twilio_charge_due'])
        call = self.call
        root = call and call._twilio_root()
        if root:
            call._twilio_total_charges(root, call._twilio_charge_legs(root))


class Call(models.Model):
    _inherit = 'connect.call'

    call_sid = fields.Char('Twilio Call SID', readonly=True, copy=False,
                           help='Root of the priced call. Older records can refer to an individual leg.')
    price = fields.Float('Call Price', readonly=True, copy=False, digits=(10, 3))
    price_unit = fields.Char('Price Unit', readonly=True, copy=False)
    price_currency = fields.Char('Price Currency', readonly=True, copy=False)
    is_price_fetched = fields.Boolean('Price Fetched', readonly=True, copy=False)
    twilio_price_state = fields.Selection([
        ('pending', 'Waiting for charges'), ('priced', 'Confirmed'),
        ('free', 'No charge'), ('unavailable', 'Incomplete charges'),
        ('mixed', 'Different currencies'),
    ], 'Pricing status', readonly=True, copy=False)
    twilio_connectivity_cost = fields.Char('Connectivity cost', readonly=True, copy=False)

    def _check_price_access(self, keys):
        if PRICING_FIELDS.intersection(keys) and not self.env.su and not self.env.user.has_group(ADMIN):
            raise AccessError('Twilio call charges are managed by Connect.')

    @api.model_create_multi
    def create(self, vals_list):
        self._check_price_access(key[8:] for key in self.env.context if key.startswith('default_'))
        for vals in vals_list:
            self._check_price_access(vals)
        return super().create(vals_list)

    def write(self, vals):
        self._check_price_access(vals)
        return super().write(vals)

    def _twilio_charge_legs(self, root):
        return self.channels.filtered(lambda ch: ch.twilio_account_sid == root.twilio_account_sid and ch.sid)

    def _twilio_prepare_charges(self, retry=False):
        self.ensure_one()
        root = self._twilio_root()
        if not root:
            return
        legs = self._twilio_charge_legs(root)
        scheduled = False
        for leg in legs.filtered(lambda ch: ch.status in CALL_END_STATUSES):
            if leg.twilio_charge_state in ('free', 'priced'):
                continue
            if leg.twilio_log_deleted_at or not valid_sid(leg.sid, 'CA'):
                leg.write({'twilio_charge_state': 'unavailable', 'twilio_charge_due': False})
            elif not leg.twilio_charge_state or retry:
                scheduled = True
                leg.write({'twilio_charge_state': 'pending', 'twilio_charge_attempts': 0,
                           'twilio_charge_due': fields.Datetime.now()})
        if scheduled:
            wake_cron(self.env, 'connect_twilio.fetch_call_prices')
        self._twilio_total_charges(root, legs, scheduled=scheduled)

    def _twilio_total_charges(self, root, legs, *, scheduled=False):
        self.ensure_one()
        units = set(legs.filtered(lambda ch: ch.twilio_charge_state == 'priced').mapped('twilio_charge_unit'))
        states = set(legs.mapped('twilio_charge_state'))
        values = {'call_sid': root.sid, 'price': 0, 'is_price_fetched': False,
                  'price_currency': False, 'price_unit': False, 'twilio_connectivity_cost': False}
        if 'pending' in states or False in states:
            state = 'pending'
        elif 'unavailable' in states:
            state = 'unavailable'
        elif len(units) > 1:
            state = 'mixed'
        elif not units:
            state = 'free'
            values['is_price_fetched'] = True
        else:
            state = 'priced'
            unit = units.pop()
            total = abs(sum(Decimal(ch.twilio_charge_amount) for ch in legs if ch.twilio_charge_state == 'priced'))
            rounded = total.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
            values.update(price=float(rounded), price_unit=unit, price_currency=unit, is_price_fetched=True,
                          twilio_connectivity_cost='%s %s' % (format(total, 'f'), unit))
        values['twilio_price_state'] = state
        # A newly queued leg must participate in the call's write conflict
        # even when the previous aggregate also happened to be pending.
        if scheduled or any(self[key] != value for key, value in values.items()):
            self.write(values)

    def action_twilio_retry_prices(self):
        self.ensure_one()
        require_admin(self)
        if not self.env['connect.settings'].get_param('fetch_call_prices'):
            raise ValidationError('Enable Fetch Call Prices in Twilio settings first.')
        if self.twilio_price_state not in ('pending', 'unavailable') or not self._twilio_root():
            raise ValidationError('No unresolved Twilio charge in the current account.')
        self._twilio_prepare_charges(retry=True)
        return True

    @api.model
    def fetch_call_prices_batch(self):
        """Read a bounded batch of verified legs. Do not fetch a caller-supplied SID."""
        require_admin(self, 'read')
        settings = self.env['connect.settings']
        account = settings.get_param('account_sid')
        if not settings.get_param('fetch_call_prices') or not valid_sid(account, 'AC'):
            return
        # A manual trigger must not split the last two legs with the cron.
        # Neither transaction would see the other one's confirmed price. The
        # lock belongs to the session because each leg commits on its own.
        self.env.cr.execute("SELECT pg_try_advisory_lock(hashtext('connect_twilio.fetch_call_prices'), 0)")
        if not self.env.cr.fetchone()[0]:
            return
        try:
            with job_transaction(self.env):
                self._twilio_fetch_price_batch(account)
        finally:
            end_failed_transaction(self.env.cr)
            self.env.cr.execute("SELECT pg_advisory_unlock(hashtext('connect_twilio.fetch_call_prices'), 0)")

    def _twilio_fetch_price_batch(self, account):
        now = fields.Datetime.now()
        deadline = monotonic() + 30
        # Older pending records can only resume via their authenticated root.
        legacy = self.search([
            ('twilio_price_state', '=', False), ('call_sid', '!=', False), ('is_price_fetched', '=', False),
            ('channels.twilio_account_sid', '=', account), ('create_date', '>=', now - timedelta(days=30)),
        ], order='id', limit=BATCH)

        def resume(call):
            if call._twilio_root() and call.channels.filtered(
                    lambda ch: ch.twilio_account_sid == account and ch.sid == call.call_sid):
                call._twilio_prepare_charges()
            else:
                # Quarantine stale references so they cannot starve the next batch.
                call.twilio_price_state = 'unavailable'

        def failed(error):
            _logger.warning('Twilio price check did not finish (%s)', type(error).__name__)

        for call in legacy:
            run_item(self.env, lambda: write_result(self.env, lambda: resume(call)), failed)
        legs = self.env['connect.channel'].search([
            ('twilio_account_sid', '=', account), ('call', '!=', False),
            ('twilio_charge_state', '=', 'pending'), ('twilio_charge_due', '<=', now),
        ], order='twilio_charge_due, id', limit=BATCH)
        out_of_time = False

        def check(leg):
            if leg.call._twilio_root() and valid_sid(leg.sid, 'CA'):
                leg._twilio_check_charge(now)
                return

            def refuse():
                leg.write({'twilio_charge_state': 'unavailable', 'twilio_charge_due': False})
                leg.call.twilio_price_state = 'unavailable'
            write_result(self.env, refuse)

        for leg in legs:
            if monotonic() >= deadline:
                out_of_time = True
                break
            run_item(self.env, lambda: check(leg), failed)
        if out_of_time or len(legs) == BATCH or len(legacy) == BATCH:
            wake_cron(self.env, 'connect_twilio.fetch_call_prices', fields.Datetime.now() + timedelta(minutes=1))
