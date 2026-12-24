"""Shared fixtures. Nothing here reaches a network: connect.message.send is
replaced on the registry class."""
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

from odoo.tests import TransactionCase, new_test_user

SENDER = '+12015550123'


class NotificationTextCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.connect_notify_text_sender = SENDER
        cls.Text = cls.env['connect.notification.text']
        cls.run_tag = uuid4().hex[:8]
        cls.author = cls._user('author')
        cls.alice = cls._user('alice', connect_notify_text='all',
                              connect_notify_text_number='+12025550147')
        cls.partner = cls.env['res.partner'].create({'name': 'Acme %s' % cls.run_tag})

    @classmethod
    def _user(cls, login, **vals):
        user = new_test_user(
            cls.env, login='%s_%s' % (login, uuid4().hex[:6]), groups='base.group_user',
            name=login.title(), **vals)
        return user

    def _post(self, record, body='Hello there', author=None, **kwargs):
        author = author or self.author
        kwargs.setdefault('message_type', 'comment')
        kwargs.setdefault('subtype_xmlid', 'mail.mt_comment')
        return record.message_post(body=body, author_id=author.partner_id.id, **kwargs)

    def _texts(self, user=None):
        domain = [('user_id', '=', user.id)] if user else []
        return self.Text.search(domain)

    def _run_cron(self):
        # A cron commits after each row; a test cursor must not.
        with patch.object(self.registry['ir.cron'], '_commit_progress',
                          return_value=float('inf')):
            self.Text._cron_send()

    @contextmanager
    def _carrier(self, status='sent', error=None, side_effect=None):
        """Replace the carrier. Yields the mock; it returns a real
        connect.message with the given status."""
        env = self.env

        def fake(recipient, body, res_id=None, res_model=None,
                 outgoing_callerid=None, **kwargs):
            return env['connect.message'].sudo().create({
                'from_number': outgoing_callerid or '',
                'to_number': recipient,
                'body': body,
                'status': status,
                'error_message': error,
            })

        with patch.object(self.registry['connect.message'], 'send',
                          side_effect=side_effect or fake) as mock:
            yield mock
