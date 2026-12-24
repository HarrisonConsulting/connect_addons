from odoo import fields, models

# A change to calendar's time fields or the location tells attendees the
# meeting moved.
EXTRA_WATCHED_FIELDS = {'location'}
# Calendar's own switches for writes that must not notify anyone.
QUIET_CONTEXT_KEYS = ('dont_notify', 'skip_attendee_notification', 'no_mail_to_attendees')
# Set while a recurrence is rewritten: the events it archives or deletes are
# replaced, not cancelled.
RECURRENCE_REWRITE_KEY = 'connect_calendar_sms_recurrence_rewrite'

TEMPLATE_BY_KIND = {
    'change': 'connect_calendar_sms.sms_template_calendar_change',
    'cancel': 'connect_calendar_sms.sms_template_calendar_cancel',
}


class CalendarEvent(models.Model):
    _inherit = 'calendar.event'

    def write(self, vals):
        recurrence_update = vals.get('recurrence_update') in ('all_events', 'future_events')
        events = self.with_context(**{RECURRENCE_REWRITE_KEY: True}) if recurrence_update else self
        archiving = vals.get('active') is False
        watching = bool((self._get_time_fields() | EXTRA_WATCHED_FIELDS) & set(vals))
        active_before = self.filtered('active')
        snapshots = {event.id: event._connect_sms_snapshot() for event in active_before} if watching else {}
        result = super(CalendarEvent, events).write(vals)
        if self._connect_sms_is_quiet():
            return result
        if archiving:
            active_before.filtered(lambda event: not event.active)._connect_sms_notify('cancel')
        elif watching:
            active_before.exists().filtered(
                lambda event: event.active and event._connect_sms_snapshot() != snapshots[event.id]
            )._connect_sms_notify('change')
        return result

    def unlink(self):
        if not self._connect_sms_is_quiet():
            self.filtered('active')._connect_sms_notify('cancel')
        return super().unlink()

    def _connect_sms_snapshot(self):
        self.ensure_one()
        return (self.start, self.stop, self.location or False)

    def _connect_sms_is_quiet(self):
        context = self.env.context
        return (context.get(RECURRENCE_REWRITE_KEY)
                or any(context.get(key) for key in QUIET_CONTEXT_KEYS)
                or self.env['ir.config_parameter'].sudo().get_param('calendar.block_mail'))

    def _connect_sms_recipients(self):
        """Attendees with a phone number who have not declined, but not the
        person making the change nor the organizer, as calendar's own SMS
        reminder leaves the organizer out."""
        self.ensure_one()
        declined_partners = self.attendee_ids.filtered_domain([('state', '=', 'declined')]).partner_id
        partners = self._mail_get_partners()[self.id].filtered(
            lambda partner: partner.phone_sanitized and partner not in declined_partners)
        return partners - self.env.user.partner_id - self.user_id.partner_id

    def _connect_sms_notify(self, kind):
        """Queue one transactional text per recipient of each upcoming event,
        for the companies whose SMS provider is Textable. Nothing is sent
        here: the SMS queue sends it."""
        template = self.env.ref(TEMPLATE_BY_KIND[kind], raise_if_not_found=False)
        if not template:
            return self.env['sms.sms']
        template = template.sudo()
        now = fields.Datetime.now()
        vals_list = []
        for event in self.filtered(lambda event: event.stop and event.stop >= now):
            company = event.user_id.company_id or self.env.company
            if company.sms_provider != 'textable':
                continue
            partners = event._connect_sms_recipients()
            if not partners:
                continue
            body = template._render_field('body', event.ids, compute_lang=True)[event.id]
            vals_list.extend({
                'number': partner.phone_sanitized,
                'partner_id': partner.id,
                'body': body,
                'record_company_id': company.id,
                'connect_category': 'transactional',
            } for partner in partners)
        return self.env['sms.sms'].sudo().create(vals_list)
