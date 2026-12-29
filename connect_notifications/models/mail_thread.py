import logging

from odoo import models
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry

_logger = logging.getLogger(__name__)


class MailThread(models.AbstractModel):
    _inherit = 'mail.thread'

    def _notify_thread(self, message, msg_vals=False, **kwargs):
        # Precedent: discuss.channel._notify_thread calls super() the same way.
        # Discuss builds its own recipients (channel members carry no uid), so
        # the texts are decided here, on the recipients_data every thread,
        # record or channel, returns.
        recipients_data = super()._notify_thread(message, msg_vals=msg_vals, **kwargs)
        if kwargs.get('scheduled_date'):
            return recipients_data
        try:
            with self.env.cr.savepoint():
                self.env['connect.notification.text']._queue_for_message(
                    self, message, msg_vals or {}, recipients_data)
        except Exception as error:  # noqa: BLE001 - a text must never break posting
            reraise_if_concurrency_retry(error)
            _logger.exception('Could not queue notification texts for %s', self._name)
        return recipients_data
