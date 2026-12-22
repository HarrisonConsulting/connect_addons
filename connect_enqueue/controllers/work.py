# -*- coding: utf-8 -*-
"""Generic work-console routes for Wave 2/3."""

from odoo import http
from odoo.http import request


class ConnectWorkController(http.Controller):

    def _resolve_agent(self):
        return request.env['connect.agent'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1)

    @http.route('/connect_enqueue/work/console_state',
                type='jsonrpc', auth='user')
    def work_console_state(self):
        agent = self._resolve_agent()
        if not agent:
            return {'agent_id': None, 'items': [], 'counts': {}}
        reservations = request.env['connect.task.reservation'].search([
            ('agent_id', '=', agent.id),
            ('state', 'in', ('offered', 'accepted')),
        ], order='offered_at desc, id desc')
        dispatcher = request.env['connect.dispatcher'].with_context(
            work_console_uid=request.env.user.id)
        items = []
        for reservation in reservations:
            items.append(dispatcher._serialize_work_item(reservation))
        items.sort(
            key=lambda item: (
                item.get('last_activity_at') or '',
                item.get('offered_at') or ''),
            reverse=True)
        provider = request.env['connect.work.provider']
        counts = provider.summarize_work_items(items)
        return {
            'agent_id': agent.id,
            'items': items,
            'counts': counts,
        }

    @http.route('/connect_enqueue/work/action',
                type='jsonrpc', auth='user')
    def work_action(self, task_id, action):
        agent = self._resolve_agent()
        if not agent:
            return {'success': False, 'error': 'agent_not_found'}
        task = request.env['connect.task'].browse(int(task_id)).exists()
        if not task:
            return {'success': False, 'error': 'task_not_found'}
        reservation = task.current_reservation_id
        if (not reservation or reservation.state == 'closed'
                or reservation.agent_id.id != agent.id):
            return {'success': False, 'error': 'forbidden'}
        provider = request.env['connect.dispatcher'].with_context(
            work_console_uid=request.env.user.id)._get_provider(
                task.task_channel or 'voice')
        if provider is False:
            return {'success': False, 'error': 'provider_not_found'}
        return provider.perform_action(task, action)
