from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from .config import _READINESS
from ..tools.dial_policy import format_refusal
from ..tools.policy import token

FROM_THE_PANEL = 'Calls on this line are placed from the phone panel, so nothing was dialed. Open the panel and dial from there.'
NOT_YOUR_CALL = 'That call is not one of yours, or Connect has no record of it.'


class User(models.Model):
    _inherit = 'connect.user'
    originate_provider = fields.Selection(
        selection_add=[('apidaze', 'APIdaze')], ondelete={'apidaze': 'set null'})


class Tool(models.Model):
    _inherit = 'connect.tool'
    adapter = fields.Selection(
        selection_add=[('apidaze', 'APIdaze')], ondelete={'apidaze': 'set null'})


class Settings(models.Model):
    _inherit = 'connect.settings'

    @api.model
    def originate_call(self, number, res_model=None, res_id=None, user=None, **kwargs):
        if self._get_originate_provider(user) != 'apidaze':
            return super().originate_call(number, res_model=res_model, res_id=res_id, user=user, **kwargs)
        actor = self.env['connect.apidaze.intent']._actor()
        if user and user.id != actor.id:
            raise AccessError(_('APIdaze originate is restricted to your own Connect user.'))
        return self._apidaze_place_call(number, kwargs.get('idempotency_key'), res_model, res_id)

    @api.model
    def _apidaze_line_tool(self, actor):
        """The APIdaze tool this call is on: the one named, else the actor's first.

        A named tool on another provider is refused, because a call never moves
        to another line on its own. An empty result means the actor has no line
        here, which the claim refuses in words.
        """
        named = self._context_tool(self.env['connect.tool']._fields['adapter'].get_values(self.env))
        if named:
            if named.adapter != 'apidaze':
                raise AccessError(_('That line is not on APIdaze, so no call was placed.'))
            return named
        return actor.connect_user.sudo()._phone_line_tools().filtered(
            lambda tool: tool.adapter == 'apidaze' and tool.company_id == self.env.company)[:1]

    @api.model
    def _apidaze_place_call(self, destination, idempotency_key=None, res_model=None, res_id=None):
        # First, so that an emergency number is told so whatever state the line is in.
        words = format_refusal(destination)
        if words:
            raise UserError(words)
        # The panel's press carries the key its call is known by. Without one, nothing in
        # this browser could show or end the call, so it is not placed.
        if not idempotency_key:
            raise UserError(FROM_THE_PANEL)
        intents = self.env['connect.apidaze.intent']
        tool = self._apidaze_line_tool(intents._actor())
        return intents._originate(
            destination, idempotency_key, self.env.company.id, res_model, res_id, tool_id=tool.id,
            caller_id=self.env.context.get('connect_caller_id'))

    @api.model
    def _apidaze_own_call(self, intent_key):
        """The caller's own call by the key the panel knows it by, from whichever company they are in now."""
        intents = self.env['connect.apidaze.intent']
        actor = intents._actor()
        call = token(intent_key) and intents.sudo().search(
            [('key', '=', intent_key), ('user_id', '=', actor.id)], limit=1)
        if not call:
            raise AccessError(NOT_YOUR_CALL)
        return call

    @api.model
    def _apidaze_end_call(self, intent_key):
        """End the caller's own call, even from a company other than the one it was placed in."""
        return self.env['connect.apidaze.intent']._cancel(intent_key, self._apidaze_own_call(intent_key).company_id.id)

    # What the phone panel asks of a call ringing in its browser. Each checks that the signed-in person
    # is one it rings, and tells anyone else only that the call is no longer ringing for them.
    @api.model
    def apidaze_answer(self, call_ref):
        """The one-time pass the browser presents to join the call it was rung for. Nothing is joined yet."""
        return {'join': self.env['connect.apidaze.inbound']._answer(call_ref)}

    @api.model
    def apidaze_decline(self, call_ref):
        return self.env['connect.apidaze.inbound']._decline(call_ref)

    @api.model
    def apidaze_hang_up(self, call_ref):
        return self.env['connect.apidaze.inbound']._hang_up(call_ref)

    @api.model
    def apidaze_look(self, call_ref):
        """How this ring stands now, as {state, reason_code}, after asking the carrier if it has been a few seconds."""
        return self.env['connect.apidaze.inbound']._poll(call_ref)

    @api.model
    def apidaze_ready(self, mic, socket):
        """What this person's browser found when it checked its microphone and the phone service socket.

        The answer is a claim of the browser, so it is only recorded on the caller's own approved browser
        seats, after the same authority a call is held to is read again, and it unlocks nothing. It takes
        no seat from the request, and says nothing when the caller has no such seat.
        """
        try:
            actor = self.env['connect.apidaze.intent']._actor()
        except AccessError:
            return {}
        connect_user = actor.connect_user.sudo()
        configs = self.env['connect.apidaze.config'].sudo().search([
            ('tool_id', 'in', connect_user._phone_line_tools().ids), ('company_id', '=', self.env.company.id),
            ('enabled', '=', True)])
        now = fields.Datetime.now()
        for config in configs:
            seat = config._ringable_phone(actor)
            if not (seat and seat.endpoint_type == 'browser'):
                continue
            try:
                config._authorize_custody(seat, actor)
            except AccessError:
                continue
            seat.sudo().with_context(connect_apidaze_readiness=_READINESS).write(
                {'ready_at': now if mic and socket else False, 'mic_ok': bool(mic)})
        return {}
