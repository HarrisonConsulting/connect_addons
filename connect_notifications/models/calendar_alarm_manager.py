from odoo import api, models


class CalendarAlarmManager(models.AbstractModel):
    _inherit = 'calendar.alarm_manager'

    @api.model
    def _send_reminder(self):
        # Precedent: calendar_sms overrides the same cron entry point and reads
        # the same due-alarm window (context lastcall) after super().
        super()._send_reminder()
        self.env['connect.notification.text']._queue_calendar_reminders()
