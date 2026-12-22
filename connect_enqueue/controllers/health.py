# -*- coding: utf-8 -*-
"""Health endpoint for dispatcher state.

Returns a JSON snapshot of the dispatcher health-check state for external
monitoring. Admin-gated via the connect.group_admin group; the
auth='user' decorator + the in-method group check serves both the route
ACL and a clean 401/403 boundary.
"""

import logging

from odoo import http
from odoo.exceptions import AccessError
from odoo.http import request

_logger = logging.getLogger(__name__)


class ConnectEnqueueHealthController(http.Controller):

    @http.route(
        '/connect_enqueue/health',
        type='jsonrpc',
        auth='user',
        methods=['POST'],
        csrf=False,
    )
    def dispatch_health(self, **kwargs):
        """Return the latest health snapshot.

        Caller must be in connect.group_admin.

        B6 (1.7.1): returns the cron-cached snapshot by default
        (operator-friendly polling at 30s no longer re-runs all
        invariants and floods event rows). Pass ``refresh=true`` to
        force a re-run.

        Error contract: never leak ORM/SQL details — wrap in clean
        message and log full traceback.
        """
        user = request.env.user
        try:
            if not user.has_group('connect.group_admin'):
                raise AccessError('Admin group required.')
            refresh = str(kwargs.get('refresh', '')).lower() in (
                '1', 'true', 'yes')
            return (request.env['connect.dispatcher.health']
                    .sudo().get_health_snapshot(refresh=refresh))
        except AccessError as e:
            _logger.warning(
                '[health] event=ctrl_error route=/connect_enqueue/health '
                'kind=access user_id=%s', user.id)
            return {'success': False, 'error': str(e)}
        except Exception:
            _logger.exception(
                '[health] event=ctrl_error route=/connect_enqueue/health '
                'user_id=%s', user.id)
            return {'success': False, 'error': 'An internal error occurred.'}
