# -*- coding: utf-8 -*-
"""Portal agent console page.

Renders the OWL console that mounts the relocated ActivityToggle + WorkConsole.
Presence and work-item data flow through the existing connect_enqueue
controllers (/connect_enqueue/agent/*, /connect_enqueue/work/*) and the
connect_agent_{id} bus channel — reused unchanged. This controller only serves
the gated page shell.
"""

from odoo import http
from odoo.http import request

from .portal_base import PortalOwlController, portal_route_guard


class ConnectPortalConsole(PortalOwlController):
    _portal_access_method = '_can_access_connect_portal'

    @http.route('/connect-portal/console', type='http', auth='user', website=True)
    @portal_route_guard
    def console_page(self, **kw):
        return self._render_portal_page('connect_portal.console_page')

    @http.route('/connect-portal/softphone/token', type='jsonrpc', auth='user', website=True)
    @portal_route_guard
    def softphone_token(self, **kw):
        """Mint a Twilio client token for the portal agent.

        Gated by the same portal access check as every other route (vs. a raw
        call_kw to connect.user, which would require granting the portal group
        ACL on connect.user). Issuance itself runs sudo and is scoped to the
        current user inside get_client_token.

        The issuing ``uid`` is returned so the softphone can detect a pop-out
        that outlived a logout: on a token refresh under a *different* session
        the uid won't match the one captured at setup, and the softphone tears
        down instead of silently re-registering the Device as the new user."""
        result = request.env['connect.user'].sudo().get_client_token()
        if isinstance(result, dict):
            result = dict(result, uid=request.env.user.id)
        return result
