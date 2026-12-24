from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import SENDER, NotificationTextCase

LOGGER = 'odoo.addons.connect_notifications.models.notification_text'


@tagged('post_install', '-at_install')
class TestSend(NotificationTextCase):

    def _row(self, body='Hi', key=None):
        return self.Text._queue(
            self.alice, body, 'chatter', key or 'test-%s' % self.env.cr.now(),
            res_model='res.partner', res_id=self.partner.id)

    def _cron(self):
        self._run_cron()

    def test_sent(self):
        row = self._row()
        with self._carrier(status='sent') as send:
            self._cron()
        self.assertEqual(row.state, 'sent')
        self.assertTrue(row.connect_message_id)
        send.assert_called_once()
        args, kwargs = send.call_args
        self.assertEqual(args, ('+12025550147', 'Hi'))
        self.assertEqual(kwargs['outgoing_callerid'], SENDER)
        self.assertEqual(kwargs['idempotency_key'], row.idempotency_key)
        self.assertFalse(kwargs['whatsapp'])
        self.assertNotIn('res_model', kwargs)
        self.assertNotIn('res_id', kwargs)

    def test_unknown_stays_unknown_and_is_not_retried(self):
        row = self._row()
        with self._carrier(status='unknown') as send:
            self._cron()
            self.assertEqual(row.state, 'unknown')
            self._cron()
        send.assert_called_once()

    def test_failed_records_error(self):
        row = self._row()
        with self._carrier(status='failed', error='Carrier said no'):
            self._cron()
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.error, 'Carrier said no')

    def test_skipped_when_sender_unset(self):
        self.env.company.connect_notify_text_sender = False
        row = self._row()
        with self._carrier() as send:
            self._cron()
        self.assertEqual(row.state, 'skipped')
        self.assertIn('sender', row.error)
        send.assert_not_called()

    def test_skipped_when_no_carrier(self):
        row = self._row()
        with self._carrier(side_effect=UserError('No messaging module can handle this message.')):
            self._cron()
        self.assertEqual(row.state, 'skipped')
        self.assertIn('No messaging module', row.error)

    def test_gate_refusal_is_failed(self):
        row = self._row()
        with self._carrier(side_effect=UserError('The Textable sender is archived.')):
            self._cron()
        self.assertEqual(row.state, 'failed')
        self.assertIn('archived', row.error)

    def test_exception_does_not_stop_batch(self):
        first = self._row('one', key='batch-1')
        second = self._row('two', key='batch-2')
        calls = []

        def flaky(recipient, body, **kwargs):
            calls.append(body)
            if body == 'one':
                raise RuntimeError('network down')
            return self.env['connect.message'].sudo().create({
                'from_number': SENDER, 'to_number': recipient, 'body': body,
                'status': 'sent'})

        with self._carrier(side_effect=flaky), self.assertLogs(LOGGER, 'ERROR'):
            self._cron()
        self.assertEqual(calls, ['one', 'two'])
        self.assertEqual(first.state, 'failed')
        self.assertIn('network down', first.error)
        self.assertEqual(second.state, 'sent')

    def test_send_exception_does_not_break_posting(self):
        self.partner.message_subscribe(partner_ids=[self.alice.partner_id.id])
        with self._carrier(side_effect=RuntimeError('boom')), self.assertLogs(LOGGER, 'ERROR'):
            message = self._post(self.partner, 'Posting works')
            self._cron()
        self.assertTrue(message.id)
        self.assertEqual(self._texts(self.alice).state, 'failed')

    def test_posting_queues_and_triggers_cron(self):
        self.partner.message_subscribe(partner_ids=[self.alice.partner_id.id])
        cron = self.env.ref('connect_notifications.cron_send_notification_texts')
        before = self.env['ir.cron.trigger'].search_count([('cron_id', '=', cron.id)])
        self._post(self.partner, 'Ping')
        after = self.env['ir.cron.trigger'].search_count([('cron_id', '=', cron.id)])
        self.assertEqual(after, before + 1)
        self.assertEqual(self._texts(self.alice).state, 'queued')

    def test_idempotency_key_is_unique(self):
        self._row(key='dup')
        self.assertFalse(self._row(key='dup'))
        self.assertEqual(self.Text.search_count([('idempotency_key', '=', 'dup')]), 1)
