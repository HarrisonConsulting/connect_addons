# -*- coding: utf-8 -*-

from odoo import _, models
from odoo.exceptions import UserError


class ConnectChannelHandlerVoice(models.AbstractModel):
    _inherit = 'connect.channel.handler.voice'

    def _twilio_client(self):
        return self.env['connect.settings'].sudo().get_client()

    def _twilio_add_participant(self, task, supervisor, action):
        """Add the supervisor as a Twilio Conference Participant.

        Returns the participant's CallSid (audit binding). Raises on
        Twilio API errors so the caller can roll back the audit row.
        """
        from urllib.parse import urljoin
        client = self._twilio_client()
        connect_user = supervisor.connect_user_id
        if not connect_user:
            raise UserError(_(
                'Supervisor agent has no connect.user; configure SIP / '
                'web phone first.'))
        if not task.conference_sid:
            raise UserError(_(
                'Task %(t)s has no active conference (state=%(s)s).',
                t=task.id, s=task.state))

        default_callerid = self.env['connect.twilio.outgoing_callerid'].sudo().search(
            [('is_default', '=', True)], limit=1)
        from_number = default_callerid.number or False
        if not from_number:
            raise UserError(_('No default outbound number configured.'))

        api_url = self.env['connect.settings'].sudo().get_param(
            'api_url') or ''
        status_url = urljoin(
            api_url, 'twilio/webhook/queue/supervisor_status')

        kwargs = dict(
            from_=from_number,
            to=(f'client:{connect_user.uri}'
                if connect_user.client_enabled
                else f'sip:{connect_user.uri}'),
            status_callback=status_url,
            status_callback_event=['completed'],
            status_callback_method='POST',
        )
        if action == 'monitor':
            beep = bool(getattr(
                task.queue_id, 'supervisor_monitor_beep', False))
            kwargs.update(muted=True, beep=beep)
        elif action == 'coach':
            agent_call_sid = self._resolve_agent_call_sid(task)
            if not agent_call_sid:
                raise UserError(_(
                    'No agent CallSid available for coaching.'))
            kwargs.update(
                coaching=True,
                call_sid_to_coach=agent_call_sid,
                muted=False, beep=False)
        elif action == 'barge':
            kwargs.update(muted=False, beep=True)
        else:
            raise UserError(_('Unknown action: %s') % action)

        participant = client.conferences(
            task.conference_sid).participants.create(**kwargs)
        return (getattr(participant, 'call_sid', None)
                or getattr(participant, 'sid', None))
