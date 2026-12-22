"""Move calls out: put a plan first in a person's order for the calls they place.

This is the only code that moves an APIdaze plan to the front of a person's voice order. It changes
one row's sequence and nothing else, then reads the stored selections back and refuses if anything
but the first voice line moved. The same press undoes it, with the target chosen from the person's
live rows. Every sentence a person reads comes from tools/words.py.
"""
import hashlib
import json

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import hmac

from ..tools import words
from .onboarding import deck_actor, seats_of
from .person_onboarding import STARTED_OVER

INPUTS = frozenset({'config_id', 'user_id', 'target_tool_id', 'confirm_switch'})
SELECTION = frozenset({'config_id', 'user_id'})
FIRST_STEP = 10


def order_text(tools):
    """TOOLS as '1. First, 2. Second'."""
    return ', '.join('%d. %s' % (index, tool.name) for index, tool in enumerate(tools, 1))


class ApidazeOutboundSwitch(models.TransientModel):
    _name = 'connect.apidaze.outbound.switch'
    _description = 'Move the calls a person places onto a plan'

    config_id = fields.Many2one(
        'connect.apidaze.config', string='Plan', required=True, ondelete='cascade',
        help='The plan whose line is moved.')
    user_id = fields.Many2one(
        'res.users', string='Person', required=True, ondelete='cascade',
        help='The person whose outgoing calls move.')
    target_tool_id = fields.Many2one(
        'connect.tool', string='Make first', ondelete='cascade',
        domain="[('id', 'in', allowed_tool_ids)]",
        help="The line that places this person's calls first. It is one of their active lines for calls.")
    allowed_tool_ids = fields.Many2many(
        'connect.tool', compute='_compute_allowed', string='Their lines',
        help="This plan's line and the lines this person already uses for calls.")
    before_order = fields.Char(
        compute='_compute_orders', string='Calls out today',
        help="The order of this person's lines for calls now, first to last.")
    after_order = fields.Char(
        compute='_compute_orders', string='After',
        help="The order after the chosen line is made first.")
    preview = fields.Char(
        compute='_compute_orders', string='What changes',
        help='The two orders, in words.')
    confirm_switch = fields.Boolean(
        string='I have read this and want it changed',
        help='Nothing changes until this is ticked.')
    binding = fields.Char(readonly=True, help='A fingerprint of what this screen was read against.')
    notice = fields.Char(readonly=True, help='Why this screen started over, if it did.')
    result = fields.Char(readonly=True, help='What the last press did, in words.')

    def _actor(self):
        return deck_actor(self, 'move a person\'s calls out')

    def _authorize(self):
        self.ensure_one()
        actor = self._actor()
        real = self.with_user(actor)
        real.check_access('read')
        real.check_access('write')
        if self.create_uid != actor:
            raise AccessError('Use your own window.')
        if self.config_id and self.config_id.company_id not in actor.company_ids:
            raise AccessError('That plan belongs to a company not available to you.')
        return real

    @api.model_create_multi
    def create(self, vals_list):
        self._actor()
        for vals in vals_list:
            if set(vals) - INPUTS:
                raise AccessError('What this screen found is kept by the server.')
        records = super().create([
            dict(vals, binding=False, notice=False, result=False) for vals in vals_list])
        for record in records:
            record._authorize()
            record._store({'binding': record._fingerprint()})
        return records

    def write(self, vals):
        if set(vals) - INPUTS:
            raise AccessError('What this screen found is kept by the server.')
        for record in self:
            record._authorize()
        result = super().write(vals)
        for record in self:
            record._authorize()
            if set(vals) & SELECTION:
                record._store({'confirm_switch': False, 'target_tool_id': record.config_id.tool_id.id,
                               'binding': record._fingerprint(), 'notice': False, 'result': False})
        return result

    def _store(self, vals):
        return super(ApidazeOutboundSwitch, self).write(vals)

    @api.model
    def _open_for(self, config, user, target=None):
        """A new Move calls out screen for USER on CONFIG, aimed at TARGET or the plan's own line."""
        self._actor()
        record = self.create({'config_id': config.id, 'user_id': user.id,
                              'target_tool_id': (target or config.tool_id).id})
        return record._open()

    def _open(self, context=None):
        return {'type': 'ir.actions.act_window', 'name': 'Move calls out', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'views': [(False, 'form')], 'target': 'new',
                'context': dict({'allowed_company_ids': self.env.companies.ids}, **(context or {}))}

    def _connect_user(self):
        return self.env['connect.user'].sudo().with_context(active_test=False).search(
            [('user', '=', self.user_id.id)], limit=1)

    def _live_rows(self):
        """The person's active rows that place calls, in the order calls try them."""
        rows = self._connect_user().ordered_tools('voice')
        return rows.filtered(lambda row: row.role == 'active' and row.tool_id.active)

    @api.depends('config_id', 'user_id')
    def _compute_allowed(self):
        for record in self:
            record.allowed_tool_ids = record._live_rows().tool_id | record.config_id.tool_id

    def _after_tools(self):
        """The person's lines for calls in the order they would have after the chosen one goes first."""
        tools = list(self._connect_user().ordered_tools('voice').tool_id)
        target = self.target_tool_id
        return [target] + [tool for tool in tools if tool != target] if target in tools else tools

    @api.depends('config_id', 'user_id', 'target_tool_id')
    def _compute_orders(self):
        for record in self:
            before = record._connect_user().ordered_tools('voice').tool_id
            after = record._after_tools()
            record.before_order = order_text(before) or '-'
            record.after_order = order_text(after) or '-'
            record.preview = words.SWITCH_PREVIEW % {
                'before': record.before_order, 'after': record.after_order}

    def _fingerprint(self):
        """What a refusal or a move depends on, so that a screen read before a change cannot apply after it."""
        config, user = self.config_id.sudo(), self.user_id.sudo()
        env = self.env(su=True)
        connect_user = self._connect_user()

        def keyed(value):
            return hmac(env, 'connect_apidaze.deck', value or '')
        data = [config.id, user.id, config.dial_enabled,
                [(row.tool_id.id, row.role, row.use, row.sequence)
                 for row in connect_user.tool_assignment_ids.sorted('id')],
                connect_user.originate_provider or '', connect_user.message_provider or '',
                [(row.endpoint_type, keyed(row.identity), row.approved)
                 for row in seats_of(self.env, config, user).sorted('id')]]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _fresh(self):
        """Whether nothing this was read against has changed. When it has, it starts over and changes nothing."""
        if self.binding and self.binding != self._fingerprint():
            self._store({'confirm_switch': False, 'binding': self._fingerprint(), 'notice': STARTED_OVER,
                         'result': False})
            return False
        return True

    def _refusal(self):
        """The words that refuse this move, in the order they are checked, or None."""
        config, user, target = self.config_id, self.user_id, self.target_tool_id
        if not self.confirm_switch:
            return words.TICK_FIRST
        is_plan = target == config.tool_id
        if is_plan:
            if not config._dialing_on():
                return words.SWITCH_CALLING_OFF
            approved = seats_of(self.env, config, user).filtered('approved')
            sip = approved.filtered(lambda seat: seat.endpoint_type == 'sipaccount')
            if approved and not sip:
                return words.SWITCH_BROWSER_ONLY
            if not sip:
                return words.NO_SEAT
            if len(sip) != 1:
                return words.MANY_SEATS
        row = self._connect_user().tool_assignment_ids.filtered(lambda assignment: assignment.tool_id == target)
        if not row or row.role != 'active' or row.use not in ('voice', 'both') or not row.tool_id.active:
            return words.SWITCH_NOT_ON_PLAN
        # Moving the plan's own row must not move texts. Another line, put back first, is checked by the
        # read-back below, which refuses if its texts moved.
        if is_plan and row.use == 'both':
            return words.SWITCH_BOTH_ROW
        return None

    def action_switch(self):
        """Make the chosen line the first the person's calls try. One row's sequence changes, nothing else."""
        self._authorize()
        if not self._fresh():
            return self._open()
        refusal = self._refusal()
        if refusal:
            raise UserError(refusal)
        connect_user, target = self._connect_user(), self.target_tool_id
        before = connect_user.ordered_tools('voice').tool_id
        if connect_user.first_tool('voice') == target:
            # Already first: nothing is written, so no note is made either.
            self._store({'confirm_switch': False, 'binding': self._fingerprint(), 'notice': False,
                         'result': words.SWITCH_DONE % {'first': target.name}})
            return self._open()
        message_provider = connect_user.message_provider
        first_message = connect_user.first_tool('message')
        live = self._live_rows().filtered(lambda row: row.use in ('voice', 'both'))
        row = live.filtered(lambda assignment: assignment.tool_id == target)
        row.write({'sequence': min(live.mapped('sequence')) - FIRST_STEP})
        connect_user.invalidate_recordset(['originate_provider', 'message_provider', 'tool_assignment_ids'])
        options = connect_user._fields['originate_provider'].get_values(self.env)
        if (connect_user.first_tool('voice') != target
                or connect_user.originate_provider != (target.adapter if target.adapter in options else False)
                or connect_user.message_provider != message_provider
                or connect_user.first_tool('message') != first_message):
            raise UserError(words.SWITCH_FAILED)
        after = connect_user.ordered_tools('voice').tool_id
        # The note goes on the person's contact, which is already a thread.
        # Precedent: /mnt/19/odoo/addons/mail/models/mail_thread.py message_post
        self.user_id.partner_id.sudo().message_post(
            body=words.SWITCH_DONE_LOG % {'before': order_text(before), 'after': order_text(after)},
            subtype_xmlid='mail.mt_note', author_id=self._actor().partner_id.id)
        self._store({'confirm_switch': False, 'binding': self._fingerprint(), 'notice': False,
                     'result': words.SWITCH_DONE % {'first': target.name}})
        return self._open({'put_back_tool_id': before[:1].id})

    def action_put_back(self):
        """Open a new screen aimed at the line that was first before. The person's live rows decide if it can be."""
        self._authorize()
        tool = self.env['connect.tool'].browse(self.env.context.get('put_back_tool_id')).exists()
        if not tool or tool not in self._live_rows().tool_id:
            raise UserError(words.SWITCH_NOT_ON_PLAN)
        return self._open_for(self.config_id, self.user_id, target=tool)
