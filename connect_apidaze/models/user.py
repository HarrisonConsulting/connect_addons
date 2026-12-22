from odoo import api, models
from odoo.exceptions import AccessError, UserError

from ..tools.policy import wss_url

NOT_YOURS = 'That caller ID is not available to you on this line, so no call was placed.'


class ConnectUser(models.Model):
    _inherit = 'connect.user'

    @api.model
    def get_client_token(self, nonce=False):
        """What the panel needs for an APIdaze line. Never the secret.

        A line with a SIP phone for its seat sends nothing from the browser, so the server holds
        everything a call uses. A line with a browser seat sends the application's key and the
        socket to use, since the browser places the call itself. The line shows when it is enabled,
        its callback address is ready, its credentials are saved, and exactly one approved seat is
        the person's. Calling turned on is not required.
        """
        if self._get_phone_provider() != 'apidaze':
            return super().get_client_token(nonce)
        return self._apidaze_line() or {'token': False}

    @api.model
    def _apidaze_line(self):
        """The caller's APIdaze line, when one approved SIP phone or browser seat is theirs.

        Only a tool the caller holds as a line in the current company, with or without a
        tool named: naming one, even as superuser, gives nobody another person's line.
        A call goes out from the current company, so a line elsewhere could not place one.
        Calling turned on is not required. Zero or several seats leave the line out.
        """
        try:
            actor = self.env['connect.apidaze.intent']._actor()
        except AccessError:
            return None
        connect_user = actor.connect_user.sudo()
        tools = connect_user._phone_line_tools().filtered(
            lambda tool: tool.adapter == 'apidaze' and tool.company_id == self.env.company)
        named = self.env.context.get('connect_tool_id')
        tool = tools.filtered(lambda tool: tool.id == named) if named else tools[:1]
        config = self.env['connect.apidaze.config'].sudo().search([('tool_id', 'in', tool.ids)], limit=1)
        if not (config and config.enabled and config.callback_ready and config.callback_hash
                and config._credentials_saved()):
            return None
        seats = connect_user._apidaze_seat(config)
        if len(seats) == 1 and seats.endpoint_type == 'browser':
            return self._apidaze_browser_line(config, seats)
        if len(seats) == 1:
            caller_ids = config._caller_ids_for(actor, seats)
        else:
            listed = config._number_rows().filtered(lambda row: row.listed and actor in row.user_ids)
            caller_ids = [e164 for e164 in listed.mapped('e164') if e164]
        if not caller_ids:
            return None
        return {'media': 'bridge', 'label': config.name, 'caller_ids': caller_ids}

    @api.model
    def _apidaze_browser_line(self, config, seat):
        """The line for a browser seat: the application's key and socket, never its secret.

        The carrier's browser client signs in with the key alone, so the key is what the panel is
        given, and whoever holds it can make the carrier fetch the application's script with any
        parameters. The one-time join token bounds only what a fetch that carries it can do, and it
        cannot tell a fetch that omits it from a real incoming call. So the key goes only to a person
        with an approved browser seat, and the seat is made from the shell only.
        """
        caller_ids = config._caller_ids_for(seat.user_id, seat)
        if not caller_ids:
            return None
        try:
            api_key = config._credentials()[0]
        except UserError:
            return None
        return {'token': api_key, 'media': 'browser', 'wss': wss_url(config.region),
                'label': config.name, 'caller_ids': caller_ids,
                'answers_only': True, 'first_run': not seat.ready_at}

    @api.model
    def _phone_line_identity(self, tool):
        """Each application is a line of its own, so two plans make two lines."""
        if tool.adapter != 'apidaze':
            return super()._phone_line_identity(tool)
        config = self.env['connect.apidaze.config'].sudo().search([('tool_id', '=', tool.id)], limit=1)
        return config._line_key() if config else 'apidaze:tool:%d' % tool.id

    def _apidaze_seat(self, config):
        """The approved SIP phones and browser seats on this line, at most two."""
        self.ensure_one()
        return self.env['connect.apidaze.endpoint'].sudo().search([
            ('config_id', '=', config.id), ('user_id', '=', self.user.id),
            ('company_id', '=', config.company_id.id), ('approved', '=', True),
            ('endpoint_type', 'in', ('sipaccount', 'browser'))], limit=2)

    def _apidaze_caller_ids(self, config):
        """What this person may call from on this application's line, the one used by default first.

        Empty unless exactly one seat is approved for them there, since a call refuses without it.
        """
        self.ensure_one()
        endpoints = self._apidaze_seat(config)
        return config._caller_ids_for(self.user, endpoints) if len(endpoints) == 1 else []

    def _apidaze_caller_id(self, config, endpoint, requested):
        """The caller ID for a call: the one asked for if it is theirs, else a refusal.

        Asking for nothing keeps the phone's approved caller ID.
        """
        self.ensure_one()
        if requested in (None, False, ''):
            return endpoint.caller_id
        if requested not in config._caller_ids_for(self.user, endpoint):
            raise AccessError(NOT_YOURS)
        return requested
