from odoo import _
from odoo.exceptions import AccessError, UserError
from odoo.addons.phone_validation.tools import phone_validation
from odoo.addons.sms.tools.sms_api import SmsApiBase

from ..models.message import TextableGateError

# Provider states for the gate refusals that name the recipient's number;
# every other refusal is a server error.
GATE_CODE_TO_PROVIDER_STATE = {
    'recipient_opted_out': 'sms_blacklist',
    'destination_not_nanp': 'wrong_number_format',
}


class SmsApiTextable(SmsApiBase):
    """Odoo's SMS sender for a company whose provider is Textable.

    The contact gate admits each text, then every message goes through
    ``connect.message._textable_send``, whose checks (campaign, opt-out,
    consent, caps, claim before post) apply Textable's own policy. Textable
    reports no delivery: an accepted send is "sent" and
    stays so.
    """

    _connect_textable = True

    PROVIDER_TO_SMS_FAILURE_TYPE = SmsApiBase.PROVIDER_TO_SMS_FAILURE_TYPE | {
        'sms_blacklist': 'sms_blacklist',
    }

    def _default_sender(self):
        """The company's default sender and the user it sends as.

        The first active number of the company, in sequence order, that has
        an assigned Connect user the number accepts as its actor; that user
        is the actor, so a send made by cron or by anyone else is attributed
        to the line's own user and keeps one idempotency key per message;
        the user who asked for the text is recorded as the requester.
        (None, None) when there is none.
        """
        numbers = self.env['connect.textable.number'].sudo().search([
            ('company_id', '=', self.company.id), ('user_ids', '!=', False)])
        for number in numbers:
            for connect_user in number.user_ids.sorted('id'):
                actor = connect_user.user
                try:
                    number.with_user(actor)._authorize_credentials()
                except AccessError:
                    continue
                return number, actor
        return None, None

    def _recipient(self, number):
        """The number in E.164 form when it can be formatted, else as given."""
        if not number:
            return False
        country = self.company.country_id
        return phone_validation.phone_format(
            number, country.code or 'US', country.phone_code or 1,
            force_format='E164', raise_exception=False)

    def _send_sms_batch(self, messages, delivery_reports_url=False):
        """Send a batch through Textable.
        See params and returns in sms/tools/sms_api.py. Each result carries
        the provider state and, when the message did not go, the reason. A
        message held back by quiet hours has no result: it stays outgoing
        and the next queue run offers it to the gate again.
        """
        sender, actor = self._default_sender()
        Message = self.env['connect.message'].with_user(actor) if actor else None
        details = self._sms_details(messages)
        results = []
        for message in messages:
            body = message.get('content') or ''
            for number_info in message.get('numbers') or []:
                uuid = number_info['uuid']
                if not sender:
                    results.append({
                        'uuid': uuid,
                        'state': 'server_error',
                        'failure_reason': _("No Textable sender number is assigned for this company."),
                    })
                    continue
                category, requester = details.get(uuid, (False, False))
                result = self._send_one(
                    Message.with_context(connect_sms_category=category),
                    sender, uuid, number_info.get('number'), body, requester)
                if result:
                    results.append(result)
        return results

    def _sms_details(self, messages):
        """The message category and the requesting user of each sms.sms in
        the batch, by uuid. The category is the sms.sms's own (a text
        written in mass mode is marketing), else marketing for a mass
        mailing's text, else none (the gate reads none as transactional).
        The requester is whoever created the sms.sms."""
        uuids = [info['uuid'] for message in messages for info in message.get('numbers') or []]
        Sms = self.env['sms.sms'].sudo()
        mailing = 'mailing_id' in Sms._fields
        return {
            sms.uuid: (
                sms.connect_category or ('marketing' if mailing and sms.mailing_id else False),
                sms.create_uid.id)
            for sms in Sms.search([('uuid', 'in', uuids)])
        }

    def _send_one(self, Message, sender, uuid, number, body, requester=False):
        """The result of one message, or None while quiet hours hold it."""
        recipient = self._recipient(number)
        if not recipient:
            return {'uuid': uuid, 'state': 'sms_number_missing'}
        try:
            sent = Message._textable_send(
                recipient, body, sender_number=sender,
                idempotency_key='sms.sms:%s' % uuid, requested_by=requester or None)
        except TextableGateError as exc:
            if exc.textable_code == 'quiet_hours':
                return None
            return {
                'uuid': uuid,
                'state': GATE_CODE_TO_PROVIDER_STATE.get(exc.textable_code, 'server_error'),
                'failure_reason': str(exc),
            }
        except UserError as exc:
            return {'uuid': uuid, 'state': 'server_error', 'failure_reason': str(exc)}
        sent = sent.sudo()
        if sent.textable_state == 'sent_unconfirmed':
            return {'uuid': uuid, 'state': 'sent', 'failure_reason': False}
        return {
            'uuid': uuid,
            'state': 'server_error',
            'failure_reason': sent.error_message or _("Textable did not accept the message."),
        }
