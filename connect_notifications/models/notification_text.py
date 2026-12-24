import logging
import re

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import html2plaintext

_logger = logging.getLogger(__name__)

MAX_BODY = 300
# Message types that are texts or notices Odoo itself produced; texting them
# would loop or add noise.
SKIPPED_MESSAGE_TYPES = ('sms', 'user_notification')
# connect.message.send raises this for a missing carrier (connect/models/message.py,
# connect.settings._get_message_provider).
NO_CARRIER_PREFIX = 'No messaging module'
# connect.message.status values that mean the carrier took the message.
EMPHASIS_TAG = re.compile(r'</?(?:b|strong|em|i|u)\b[^>]*>', re.IGNORECASE)
FAILED_STATUSES = ('failed', 'undelivered', 'canceled')


class ConnectNotificationText(models.Model):
    _name = 'connect.notification.text'
    _description = 'Notification Text'
    _order = 'id desc'

    user_id = fields.Many2one(
        'res.users', string='User', required=True, ondelete='cascade', index=True,
        help='The user the text is for.')
    company_id = fields.Many2one(
        'res.company', string='Company', required=True, ondelete='cascade',
        help='The company whose notification sender number the text goes from.')
    number = fields.Char(
        required=True, help='The number the text is sent to.')
    body = fields.Text(
        required=True, help='The text exactly as it is sent.')
    kind = fields.Selection(
        [('chatter', 'Message'), ('calendar', 'Calendar reminder')],
        required=True, default='chatter',
        help='What caused the text.')
    state = fields.Selection(
        [
            ('queued', 'Queued'),
            ('sent', 'Sent'),
            ('unknown', 'Outcome Unknown'),
            ('failed', 'Failed'),
            ('skipped', 'Skipped'),
        ],
        default='queued', required=True, index=True,
        help='Sent means the carrier took the text. Outcome Unknown means the '
             'carrier did not say; it is never sent again by itself. Skipped '
             'means nothing was sent, and the error says why.')
    res_model = fields.Char(help='The model of the record the text is about.')
    res_id = fields.Many2oneReference(
        model_field='res_model', string='Record',
        help='The record the text is about.')
    mail_message_id = fields.Many2one(
        'mail.message', string='Message', ondelete='set null',
        help='The message that caused the text.')
    calendar_event_id = fields.Many2one(
        'calendar.event', string='Event', ondelete='set null',
        help='The calendar event the reminder is for.')
    connect_message_id = fields.Many2one(
        'connect.message', string='Connect Message', ondelete='set null',
        help='The message the carrier handled.')
    error = fields.Text(help='Why the text was not sent, or what the carrier reported.')
    idempotency_key = fields.Char(
        required=True, readonly=True, copy=False,
        help='Identifies the text so the same event never produces it twice.')

    _idempotency_key_unique = models.Constraint(
        'unique(idempotency_key)',
        'This notification text was already queued.')

    # ------------------------------------------------------------------
    # Queueing
    # ------------------------------------------------------------------

    @api.model
    def _queue(self, user, body, kind, key, **vals):
        """Queue one text for ``user`` unless the key was queued before.
        Returns the new row, or an empty recordset."""
        number = user._connect_notify_number()
        if not number:
            return self.browse()
        if self.sudo().search_count([('idempotency_key', '=', key)]):
            return self.browse()
        return self.sudo().create({
            'user_id': user.id,
            'company_id': user.sudo().company_id.id,
            'number': number,
            'body': body,
            'kind': kind,
            'idempotency_key': key,
            **vals,
        })

    @api.model
    def _trigger_send(self):
        cron = self.env.ref('connect_notifications.cron_send_notification_texts', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model
    def _plain(self, html):
        # Emphasis tags are dropped first: html2plaintext would print them
        # as *stars*, which read badly on a basic phone. Links keep their
        # text only; a text has to make sense without a link.
        html = EMPHASIS_TAG.sub('', html or '')
        text = html2plaintext(html, include_references=False)
        return re.sub(r'\s+', ' ', text).strip()

    @api.model
    def _truncate(self, text):
        if len(text) <= MAX_BODY:
            return text
        return text[:MAX_BODY - 1].rstrip() + '…'

    @api.model
    def _queue_for_message(self, record, message, msg_vals, recipients_data):
        """Queue the texts a posted message earns, from the recipients_data
        its thread returned."""
        def value(name):
            return message[name] if message else msg_vals.get(name)

        if not message or not message.id:
            return
        if value('message_type') in SKIPPED_MESSAGE_TYPES:
            return
        plain = self._plain(value('body'))
        if not plain:
            return
        author = value('author_id')
        author_id = author.id if author else False
        partner_ids = {r['id'] for r in recipients_data or () if r.get('id')}
        partner_ids.discard(author_id)
        if not partner_ids:
            return
        users = self.env['res.users'].sudo().search([
            ('partner_id', 'in', list(partner_ids)),
            ('share', '=', False),
            ('active', '=', True),
            ('connect_notify_text', '!=', 'never'),
        ], order='id')
        if not users:
            return
        is_direct_channel = record._name == 'discuss.channel' and record.channel_type == 'chat'
        addressed = set(message.partner_ids.ids)
        who = (author.name if author else '') or value('email_from') or self.env.company.name
        if is_direct_channel:
            text = '%s: %s' % (who, plain)
        else:
            text = '%s: %s — %s' % (who, record.sudo().display_name or record._description, plain)
        text = self._truncate(text)
        seen = set()
        queued = self.browse()
        for user in users:
            if user.partner_id.id in seen:
                continue
            seen.add(user.partner_id.id)
            if user.connect_notify_text == 'direct' and not (
                    is_direct_channel or user.partner_id.id in addressed):
                continue
            queued |= self._queue(
                user, text, 'chatter', 'chatter-%s-%s' % (message.id, user.id),
                res_model=record._name, res_id=record.id, mail_message_id=message.id)
        if queued:
            self._trigger_send()

    @api.model
    def _queue_calendar_reminders(self):
        """Queue one text per (event, alarm, user) for the reminders that
        became due since the last cron run."""
        manager = self.env['calendar.alarm_manager']
        now = fields.Datetime.now()
        queued = self.browse()
        for alarm_type in ('email', 'notification'):
            events_by_alarm = manager._get_events_by_alarm_to_notify(alarm_type)
            for alarm_id, event_ids in events_by_alarm.items():
                events = self.env['calendar.event'].sudo().browse(event_ids).filtered(
                    lambda event: event.stop > now)
                for event in events:
                    partners = event.attendee_ids.filtered(
                        lambda attendee: attendee.state != 'declined').partner_id
                    users = self.env['res.users'].sudo().search([
                        ('partner_id', 'in', partners.ids),
                        ('share', '=', False),
                        ('active', '=', True),
                        ('connect_notify_text_calendar', '=', True),
                    ], order='id')
                    for user in users:
                        queued |= self._queue(
                            user, self._reminder_body(event, user), 'calendar',
                            'calendar-%s-%s-%s' % (event.id, alarm_id, user.id),
                            res_model='calendar.event', res_id=event.id,
                            calendar_event_id=event.id)
        if queued:
            self._trigger_send()

    @api.model
    def _reminder_body(self, event, user):
        zone = user.sudo().tz or 'UTC'
        start = fields.Datetime.context_timestamp(self.with_context(tz=zone), event.start)
        when = start.strftime('%a %d %b') if event.allday else start.strftime('%a %d %b %H:%M')
        parts = ['Reminder:', event.name, when]
        if event.location:
            parts.append(event.location)
        return self._truncate(' '.join(parts))

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    @api.model
    def _cron_send(self, limit=100):
        """Send the queued texts, one at a time, committing after each so a
        text that went out is never sent again by a later failure."""
        rows = self.search([('state', '=', 'queued')], order='id', limit=limit)
        self.env['ir.cron']._commit_progress(remaining=len(rows))
        for row in rows:
            row._send_one()
            self.env['ir.cron']._commit_progress(1)

    def _send_one(self):
        """Hand one text to ``connect.message.send``, where the contact gate
        decides it. The send names no record: a carrier writes a note on the
        record it is given, which would copy each text into its chatter and
        notify its followers again."""
        self.ensure_one()
        sender = (self.company_id.sudo().connect_notify_text_sender or '').strip()
        if not sender:
            return self._finish('skipped', error=self.env._(
                'No notification sender number is set for %s.', self.company_id.name))
        try:
            with self.env.cr.savepoint():
                result = self.env['connect.message'].sudo().with_company(self.company_id).send(
                    self.number, self.body, outgoing_callerid=sender,
                    idempotency_key=self.idempotency_key, whatsapp=False)
        except UserError as exc:
            message = str(exc)
            if message.startswith(NO_CARRIER_PREFIX):
                return self._finish('skipped', error=message)
            return self._finish('failed', error=message)
        except Exception as exc:  # noqa: BLE001 - one text never stops the batch
            _logger.exception('Notification text %s failed', self.id)
            return self._finish('failed', error=str(exc) or type(exc).__name__)
        status = ((result.status if result else '') or '').lower()
        error = (result.error_message if result else '') or False
        if not result or status == 'unknown':
            state = 'unknown'
        elif status in FAILED_STATUSES:
            state = 'failed'
        else:
            state = 'sent'
        return self._finish(state, error=error, connect_message=result)

    def _finish(self, state, error=False, connect_message=None):
        vals = {'state': state, 'error': error}
        if connect_message:
            vals['connect_message_id'] = connect_message.id
        self.write(vals)
