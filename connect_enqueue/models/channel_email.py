# -*- coding: utf-8 -*-
"""connect.channel.handler.email — mail.thread email channel.

Offer: assign mail.thread.user_id to the agent's user; bus emit so the
agent's email panel surfaces the new task. Accept fires on the first
agent read (or first agent reply) — the controllers/email.py shim
listens to mail.message create events. Close fires when the agent
replies AND marks done.

Supervisor primitives:
    monitor — add supervisor to mail.thread `message_partner_ids` (CC).
    coach   — N/A for email (asynchronous; documented).
    barge   — supervisor reply-as-supervisor (transitions agent off).
"""

import logging

from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class ConnectChannelHandlerEmail(models.AbstractModel):
    _name = 'connect.channel.handler.email'
    _inherit = 'connect.channel.handler'
    _description = 'Email Channel Handler (mail.thread)'

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_thread(self, task):
        """Resolve the mail.thread record from `task.mail_thread_model` +
        `task.mail_thread_res_id`. Returns recordset or empty.

        When the resolved model is an AbstractModel (e.g. mail.thread
        itself, mail.activity.mixin), there is no DB table to write to.
        Detect via ``not Model._auto`` and return empty + WARNING so the
        caller's silent ``return False`` doesn't hide a misconfiguration.

        Precedent: mail.alias / mail.thread infrastructure routes inbound
        mail to a model record by Message-ID — that record is what we
        store the polymorphic reference to.
          /mnt/odoo/19.0/odoo/addons/mail/models/mail_thread.py
        """
        if not task.mail_thread_model or not task.mail_thread_res_id:
            return self.env['mail.thread']
        Model = self.env.get(task.mail_thread_model)
        if Model is None:
            return self.env['mail.thread']
        # AbstractModel detection. Models without a DB table have
        # ``_auto = False``; writes would raise. Surface as structured
        # WARNING so the deployment fixes the polymorphic FK.
        if not getattr(Model, '_auto', True):
            _logger.warning(
                '[channel:email] event=channel_error task_id=%s '
                'reason=abstract_model_unwritable model=%s',
                task.id, task.mail_thread_model)
            return self.env['mail.thread']
        try:
            return Model.browse(task.mail_thread_res_id).exists()
        except Exception:
            return self.env['mail.thread']

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def offer(self, reservation):
        """Email offer = assign the mail.thread to the agent's user.

        For models that support mail.thread (helpdesk.ticket, crm.lead,
        custom), the conventional `user_id` field gets set. Models
        without `user_id` are silently skipped — the task is still
        offered, the agent just won't receive a native Odoo email
        assignment notification.
        """
        task = reservation.task_id
        thread = self._resolve_thread(task)
        if thread:
            connect_user = reservation.agent_id.connect_user_id
            user = connect_user.user if connect_user else False
            if user and 'user_id' in thread._fields:
                try:
                    thread.sudo().write({'user_id': user.id})
                except Exception as exc:
                    _logger.exception(
                        '[channel:email] event=channel_error task_id=%s '
                        'reason=thread_assign_failed', task.id)
                    self._record_channel_error(
                        task, reservation,
                        f'email thread_assign failed: {exc!s}')
                    return False
        _logger.info(
            '[channel:email] event=channel_offer channel=email '
            'task_id=%s agent_id=%s handler_class=%s',
            task.id, reservation.agent_id.id, self._name)
        return True

    def accept(self, reservation):
        """Accept = agent reads the thread (controllers/email.py hook)."""
        return reservation._accept()

    def close(self, reservation, outcome):
        """Close = agent replied AND marked done (or session timeout)."""
        return reservation._close(outcome)

    def get_console_subtitle(self, task, reservation=None):
        record = self.get_accessible_source_record(task)
        if record:
            return _('Open %(model)s in Odoo', model=(
                getattr(record, '_description', None) or record._name))
        return _('Open the underlying record in Odoo')

    def get_supported_actions(self, task, reservation=None):
        actions = []
        if reservation and reservation.state == 'offered':
            actions.append(
                self._make_action('mark_read', _('Mark Read'), 'secondary'))
        if reservation and reservation.state != 'closed':
            actions.append(
                self._make_action(
                    'complete_routing', _('Complete Routing'), 'primary'))
        return actions

    def perform_action(self, task, action):
        task.ensure_one()
        reservation = task.current_reservation_id
        if not reservation or reservation.state == 'closed':
            return {'success': True, 'noop': True}
        if action == 'mark_read':
            if reservation.state != 'offered':
                return {'success': True, 'noop': True}
            self.accept(reservation)
            return {'success': True}
        if action == 'complete_routing':
            self.close(reservation, 'completed')
            return {'success': True}
        return super().perform_action(task, action)

    # ------------------------------------------------------------------
    # Supervisor primitives
    # ------------------------------------------------------------------

    def monitor(self, task, supervisor):
        """Add supervisor to thread message followers (CC equivalent)."""
        thread = self._resolve_thread(task)
        if not thread:
            _logger.error(
                '[channel:email] event=channel_error task_id=%s '
                'reason=no_thread action=monitor', task.id)
            return False
        sup_user = supervisor.connect_user_id.user if supervisor.connect_user_id else False
        if not sup_user:
            return False
        try:
            partner = sup_user.partner_id
            if partner:
                thread.sudo().message_subscribe(partner_ids=[partner.id])
        except Exception as exc:
            _logger.exception(
                '[channel:email] event=channel_error task_id=%s '
                'reason=monitor_subscribe_failed', task.id)
            self._record_channel_error(
                task, None, f'email monitor_subscribe failed: {exc!s}')
            return False
        _logger.info(
            '[channel:email] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=monitor', task.id, supervisor.id)
        return True

    def coach(self, task, supervisor):
        """Coach is N/A for asynchronous email channels."""
        _logger.info(
            '[channel:email] event=supervisor_skip task_id=%s '
            'supervisor_id=%s mode=coach reason=email_async',
            task.id, supervisor.id)
        return False

    def barge(self, task, supervisor):
        """Barge = supervisor takes over the thread (reassigns user_id)."""
        thread = self._resolve_thread(task)
        if not thread:
            _logger.error(
                '[channel:email] event=channel_error task_id=%s '
                'reason=no_thread action=barge', task.id)
            return False
        sup_user = supervisor.connect_user_id.user if supervisor.connect_user_id else False
        if not sup_user:
            return False
        try:
            if 'user_id' in thread._fields:
                thread.sudo().write({'user_id': sup_user.id})
        except Exception as exc:
            _logger.exception(
                '[channel:email] event=channel_error task_id=%s '
                'reason=barge_reassign_failed', task.id)
            self._record_channel_error(
                task, None, f'email barge_reassign failed: {exc!s}')
            return False
        _logger.info(
            '[channel:email] event=supervisor_join task_id=%s '
            'supervisor_id=%s mode=barge', task.id, supervisor.id)
        return True
