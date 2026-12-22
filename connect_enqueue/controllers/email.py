# -*- coding: utf-8 -*-
"""Email channel routing entry points.

Most inbound-email work happens via Odoo's existing mail.alias / mail.thread
infrastructure (precedent: /mnt/odoo/19.0/odoo/addons/helpdesk/models/
helpdesk_ticket.py — `_message_new`, `_mail_get_partner_fields`).

This controller exposes a thin jsonrpc surface for agent-initiated state
transitions:
    /connect_enqueue/email/mark_read   — agent opened the thread
    /connect_enqueue/email/mark_done   — agent replied + closed the task
    /connect_enqueue/email/link_thread — bind a mail.thread record to a
                                         connect.task post-hoc

The mail.thread create -> connect.task pipeline is a model hook on the
target mail.thread-inheriting model (helpdesk.ticket etc.); each
deployment chooses which model bridges to connect.task. The example
hook would override `_message_new` and call:
    self.env['connect.task'].create({
        'queue_id': ...,
        'task_channel': 'email',
        'mail_thread_model': self._name,
        'mail_thread_res_id': record.id,
        'last_activity_at': fields.Datetime.now(),
    })

Channel isolation: every external call is wrapped in try/except;
structured event= keys on every log line.
"""

import logging

from odoo import _, fields, http
from odoo.exceptions import UserError
from odoo.http import request

from odoo.addons.connect_enqueue.controllers.agent import caller_owns_task

_logger = logging.getLogger(__name__)


class ConnectEmailController(http.Controller):

    @http.route('/connect_enqueue/email/mark_read',
                type='jsonrpc', auth='user')
    def email_mark_read(self, task_id):
        """Agent opened the email thread — accept the reservation.

        Explicit ``.sudo()`` on the env reads so the agent (who may not
        own the underlying mail.thread record) can still flip the
        reservation. Authorization for the action is the ``auth='user'``
        check on the route itself.
        """
        try:
            task = request.env['connect.task'].sudo().browse(
                int(task_id)).exists()
            if not task:
                return {'success': False, 'error': 'task_not_found'}
            if not caller_owns_task(task):
                return {'success': False, 'error': 'forbidden'}
            if task.task_channel != 'email':
                return {'success': False, 'error': 'wrong_channel'}
            res = task.current_reservation_id
            if not res or res.state != 'offered':
                _logger.debug(
                    '[email] event=convo_state task_id=%s from=%s to=noop '
                    'reason=no_offered_reservation',
                    task.id, res.state if res else 'none')
                return {'success': True, 'noop': True}
            handler = request.env[
                'connect.dispatcher'].sudo()._get_handler('email')
            if handler is not False:
                handler.accept(res)
            _logger.info(
                '[email] event=email_link task_id=%s '
                'mail_thread_id=%s action=accepted',
                task.id, task.mail_thread_res_id)
            return {'success': True}
        except Exception:
            _logger.exception(
                '[email] event=channel_error reason=mark_read_raised '
                'task_id=%s', task_id)
            return {'success': False, 'error': 'internal'}

    @http.route('/connect_enqueue/email/mark_done',
                type='jsonrpc', auth='user')
    def email_mark_done(self, task_id):
        """Agent replied + closing the task as completed."""
        try:
            task = request.env['connect.task'].sudo().browse(
                int(task_id)).exists()
            if not task or task.task_channel != 'email':
                return {'success': False, 'error': 'invalid_task'}
            if not caller_owns_task(task):
                return {'success': False, 'error': 'forbidden'}
            res = task.current_reservation_id
            if not res:
                return {'success': True, 'noop': True}
            handler = request.env[
                'connect.dispatcher'].sudo()._get_handler('email')
            if handler is not False:
                handler.close(res, 'completed')
            _logger.info(
                '[email] event=email_link task_id=%s '
                'mail_thread_id=%s action=closed',
                task.id, task.mail_thread_res_id)
            return {'success': True}
        except Exception:
            _logger.exception(
                '[email] event=channel_error reason=mark_done_raised '
                'task_id=%s', task_id)
            return {'success': False, 'error': 'internal'}

    @http.route('/connect_enqueue/email/link_thread',
                type='jsonrpc', auth='user')
    def email_link_thread(self, task_id, model, res_id):
        """Bind an Odoo record to an existing connect.task."""
        try:
            task = request.env['connect.task'].sudo().browse(
                int(task_id)).exists()
            if not task:
                return {'success': False, 'error': 'task_not_found'}
            if not caller_owns_task(task):
                return {'success': False, 'error': 'forbidden'}
            # Validate the link target rather than storing an arbitrary model
            # string: the model must be registered and the caller must be able
            # to read the record they are binding.
            if model not in request.env:
                return {'success': False, 'error': 'bad_model'}
            record = request.env[model].browse(int(res_id))
            if not record.exists() or not record.has_access('read'):
                return {'success': False, 'error': 'record_not_found'}
            task.write({
                'mail_thread_model': model,
                'mail_thread_res_id': int(res_id),
                'last_activity_at': fields.Datetime.now(),
            })
            request.env['connect.work.binding'].sudo().create({
                'task_id': task.id,
                'source_model': model,
                'source_res_id': int(res_id),
            })
            _logger.info(
                '[email] event=email_link task_id=%s '
                'mail_thread_id=%s model=%s', task.id, res_id, model)
            return {'success': True}
        except Exception:
            _logger.exception(
                '[email] event=channel_error reason=link_thread_raised '
                'task_id=%s', task_id)
            return {'success': False, 'error': 'internal'}
