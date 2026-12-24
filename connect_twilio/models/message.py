# -*- coding: utf-8 -*-
import ast
import logging

from markupsafe import Markup
from twilio.twiml.messaging_response import MessagingResponse

from odoo import _, models, fields, api, SUPERUSER_ID, release
from odoo.exceptions import ValidationError

from odoo.addons.connect.tools.contact_contract import (
    TEXT_CHANNELS, ContactRefused, normalize_destination, register_honoured_revocation,
)

logger = logging.getLogger(__name__)

# Twilio's default opt-out and opt-in keywords, matched as the whole message.
TWILIO_OPTOUT_WORDS = frozenset({'stop', 'stopall', 'unsubscribe', 'cancel', 'end', 'quit'})
TWILIO_OPTIN_WORDS = frozenset({'start', 'yes', 'unstop'})
# Whether the Twilio account's own opt-out handling is on: on, off or unknown.
CARRIER_OPTOUT_PARAM = 'connect_twilio.carrier_optout_handling'


def _same_line_stop(env, request, subject):
    """The standing Twilio keyword STOP from this recipient to this sending
    number, by text. A later START, YES or UNSTOP to the same number ends it,
    as Twilio's own handling does."""
    if env['ir.config_parameter'].sudo().get_param(CARRIER_OPTOUT_PARAM) != 'on':
        return None
    if not subject or not request.sender:
        return None
    lines = env['connect.twilio.number'].sudo().search([]).mapped('phone_number')
    if request.sender not in {normalize_destination(line) for line in lines if line}:
        return None
    rows = env['connect.contact.revocation'].sudo().search([
        ('source', '=', 'twilio'),
        ('kind', '=', 'keyword'),
        ('subject_commitment', '=', subject),
        ('line_e164', '=', request.sender),
        ('channel', 'in', TEXT_CHANNELS),
    ], order='received_at desc, id desc')
    for row in rows:
        if row.keyword in TWILIO_OPTOUT_WORDS:
            return {'revocation_id': row.id, 'keyword': row.keyword}
        if row.keyword in TWILIO_OPTIN_WORDS:
            return None
    return None


register_honoured_revocation(
    'twilio_same_line_keyword', ('twilio', 'sms_twilio'), TEXT_CHANNELS,
    'contact_revocation', 'same sending number, sms and mms',
    "Twilio's keyword opt-out for the sending number, when the account has it on",
    _same_line_stop)


class ConnectMessage(models.Model):
    _inherit = 'connect.message'

    message_sid = fields.Char('Message SID', help='Identifier the carrier gave the message.')
    account_sid = fields.Char('Account SID', help='Twilio account the message went through.')
    messaging_service_sid = fields.Char('Messaging Service SID',
        help='Twilio messaging service the message went through.')

    @api.model
    def _own_lines(self):
        """Twilio numbers and WhatsApp senders this database sends from, archived ones included."""
        lines = super()._own_lines()
        numbers = self.env['connect.twilio.number'].sudo().with_context(active_test=False)
        senders = self.env['connect.whatsapp_sender'].sudo().with_context(active_test=False)
        numbers = (
            numbers.search([]).mapped('phone_number') + senders.search([]).mapped('number'))
        lines.update(dict.fromkeys(filter(None, numbers), 'twilio'))
        return lines

    @api.private
    @api.model
    def receive(self, params):
        try:
            if params.get('AccountSid') != self.env[
                'connect.settings'
            ].get_param('account_sid'):
                logger.warning(
                    "Received Twilio SMS webhook with incorrect AccountSid"
                )
                return
            if params.get('SmsStatus') == 'received':
                logger.info(
                    "Received Twilio SMS webhook data:\n%s", params
                )
                from_number = params.get('From')
                to_number = params.get('To')
                values = self.get_receive_message_values(params)
                sid = values.get('message_sid')
                if sid and self.sudo().search_count([('message_sid', '=', sid)]):
                    # A retried webhook for a message already recorded.
                    return str(MessagingResponse())
                if 'whatsapp:' in from_number:
                    from_number = from_number.replace('whatsapp:', '')
                    to_number = to_number.replace('whatsapp:', '')
                    values.update(
                        {
                            'message_type': 'WhatsApp',
                            'from_number': from_number,
                            'to_number': to_number,
                        }
                    )
                self._record_contact_intake(params, from_number, to_number)
                # Determine parent and target
                original_sid = (
                    params.get('OriginalRepliedMessageSid')
                    or params.get('originalrepliedmessagesid')
                    or next(
                        (
                            params[k]
                            for k in params.keys()
                            if str(k).lower()
                            == 'originalrepliedmessagesid'
                        ),
                        None,
                    )
                )
                parent_msg = False
                if original_sid:
                    parent_msg = self.env['connect.message'].search(
                        [('message_sid', '=', original_sid)], limit=1
                    )
                last_message = False
                if not parent_msg:
                    last_message = self.env['connect.message'].search(
                        [
                            ('from_number', '=', to_number),
                            ('to_number', '=', from_number),
                        ],
                        order='create_date desc',
                        limit=1,
                    )
                target_msg = parent_msg or last_message
                valid_target = False
                if (
                    target_msg
                    and target_msg.res_model
                    and target_msg.res_id
                ):
                    target_rec = (
                        self.env[target_msg.res_model]
                        .sudo()
                        .browse(target_msg.res_id)
                    )
                    if target_rec.exists():
                        values.update(
                            {
                                'res_model': target_msg.res_model,
                                'res_id': target_msg.res_id,
                            }
                        )
                        valid_target = True
                    else:
                        logger.warning(
                            'Target record %s(%s) does not exist anymore',
                            target_msg.res_model,
                            target_msg.res_id,
                        )
                        target_msg = False
                partner = self._message_partner(
                    from_number, values.get('res_model'), values.get('res_id'),
                    reply_to=parent_msg or last_message)
                if partner:
                    values.update({'partner': partner.id})
                if parent_msg:
                    values.update({'parent_message': parent_msg.id})
                message = (
                    self.env['connect.message'].sudo().create(values)
                )
                # Message destination handling
                if not valid_target:
                    target_msg = message
                    valid_target = True
                    # sudo: this runs as the webhook user, and the routing
                    # configuration is deliberately admin-only, so an
                    # unprivileged read raised AccessError and the except
                    # below swallowed it -- the whole inbound message was
                    # dropped with only "Error handling incoming SMS" logged.
                    config = self.env[
                        'connect.twilio.message_configuration'
                    ].sudo().search(
                        [('number.phone_number', '=', to_number)], limit=1
                    )
                    dest_model = (
                        config.destination
                        if config and config.destination
                        else 'res.partner'
                    )
                    defaults = {}
                    if config and config.default_values:
                        try:
                            defaults = dict(
                                ast.literal_eval(
                                    config.default_values or '{}'
                                )
                            )
                        except Exception as e:
                            logger.error(
                                'Invalid default data: %s\n%s',
                                config.default_values,
                                e,
                            )
                    if dest_model in self.env:
                        try:
                            new_rec = (
                                self.env[dest_model]
                                .with_context(
                                    mail_create_nosubscribe=True
                                )
                                .sudo()
                                .create_record_from_message(
                                    message, default_values=defaults
                                )
                            )
                            if new_rec:
                                target_msg.write(
                                    {
                                        'res_model': dest_model,
                                        'res_id': new_rec.id,
                                    }
                                )
                        except Exception as e:
                            logger.warning(
                                'create_record_from_message failed for %s: %s',
                                dest_model,
                                e,
                            )
                    else:
                        logger.warning(
                            'Destination model %s not found', dest_model
                        )
                # Add message to chatter
                if (
                    valid_target
                    and target_msg
                    and target_msg.res_model
                    and target_msg.res_id
                ):
                    obj = (
                        self.env[target_msg.res_model]
                        .with_user(SUPERUSER_ID)
                        .browse(target_msg.res_id)
                    )
                    if obj.exists() and hasattr(obj, 'message_post'):
                        # The body is escaped by Markup.format. Media is a text
                        # link to the message: readers of this record may lack
                        # access to the media route, which would show a broken image.
                        if message.media_ids:
                            body = Markup(
                                "<div class='d-flex flex-row'>"
                                "<span class='px-1'>{}</span>"
                                "<br/><a href='/web#id={}&model=connect.message&view_type=form'>{}</a>"
                                "</div>"
                            ).format(values.get('body') or '', message.id, _('Media in Connect'))
                        else:
                            body = Markup(
                                "<div class='d-flex flex-row px-1'>"
                                "<span class='px-1'>{}</span></div>"
                            ).format(values.get('body') or '')
                        link = Markup(
                            '<small><a href="/web#id={}&model=connect.message&view_type=form">'
                            'Message</a></small>'.format(message.id)
                        )
                        body = Markup(str(body) + str(link))
                        mt_comment = self.env.ref(
                            'mail.mt_comment'
                        ).id
                        kwargs = {
                            'body': body,
                            'subtype_id': mt_comment,
                            'message_type': message.message_type,
                        }
                        if partner:
                            kwargs.update({'author_id': partner.id})
                        chatter = obj.with_context(
                            mail_create_nosubscribe=True
                        ).message_post(**kwargs)
                        chatter.connect_message = message
                        self.env[
                            'connect.settings'
                        ].connect_reload_view(target_msg.res_model)
            else:
                # Update message status
                logger.info(
                    "Received Update Twilio SMS webhook data:\n%s", params
                )
                message = (
                    self.env['connect.message']
                    .sudo()
                    .search(
                        [
                            (
                                'message_sid',
                                '=',
                                params.get('MessageSid'),
                            )
                        ]
                    )
                )
                message.update({'status': params.get('SmsStatus')})
                if params.get('SmsStatus') == 'failed':
                    message.update(
                        {
                            'error_code': params.get('ErrorCode'),
                            'error_message': params.get('ErrorMessage'),
                            'has_error': True,
                        }
                    )
        except Exception as e:
            logger.error("Error handling incoming SMS: %s", e)
        return str(MessagingResponse())

    def send(
        self,
        recipient,
        body,
        res_id=None,
        res_model=None,
        outgoing_callerid=None,
        **kwargs,
    ):
        if self.env['connect.settings']._get_message_provider() != 'twilio':
            return super().send(
                recipient, body, res_id=res_id, res_model=res_model,
                outgoing_callerid=outgoing_callerid, **kwargs)
        sender_user = self.env.user
        if res_model and res_id:
            # Texting a record needs sight of it: a person who may read a
            # contact may text it, whether or not they may edit it.
            target = self.env[res_model].browse(res_id)
            if release.version_info[0] >= 18:
                target.check_access('read')
            else:
                target.check_access_rights('read')
                target.check_access_rule('read')
        # WhatsApp first with a fall back to SMS, unless the caller names the
        # channel.
        whatsapp = kwargs.get('whatsapp')
        message_data = {
            'message_type': 'WhatsApp',
            'to_number': recipient,
            'body': body,
            'sender_user': sender_user.id,
            'res_id': res_id,
            'res_model': res_model,
            'status': 'sent',
        }
        if outgoing_callerid:
            sender = outgoing_callerid
        else:
            number = sender_user.connect_user.twilio_outgoing_callerid
            if not number:
                raise ValidationError(
                    _('You dont have an outgoing callerid number!')
                )
            sender = number.number
        message = None
        if whatsapp is None or whatsapp:
            message = self.client_send(recipient, sender, body, whatsapp=True)
        if not message and not whatsapp:
            message = self.client_send(recipient, sender, body)
            message_data['message_type'] = 'sms'
        if not message:
            raise ValidationError(
                _('Unexpected error! Contact admin or maintainer!')
            )
        partner = self._message_partner(recipient, res_model, res_id)
        message_data.update(
            {
                'account_sid': message.account_sid,
                'from_number': sender,
                'partner': partner.id,
                'messaging_service_sid': message.messaging_service_sid,
                'num_media': message.num_media,
                'error_code': message.error_code,
                'error_message': message.error_message,
                'message_sid': message.sid,
            }
        )
        message = self.env['connect.message'].sudo().create(message_data)
        # Add message to chatter
        if res_model and res_id:
            mt_note = self.env.ref('mail.mt_note').id
            obj = (
                self.env[res_model]
                .with_user(SUPERUSER_ID)
                .browse(res_id)
            )
            if hasattr(obj, 'message_post'):
                link = Markup(
                    '<small><a href="/web#id={}&model=connect.message&view_type=form">'
                    'Message</a></small>'.format(message.id)
                )
                chat_body = Markup('%s<br/>%s') % (body, link)
                kwargs = {
                    'body': chat_body,
                    'subtype_id': mt_note,
                    'message_type': message.message_type,
                }
                kwargs.update(
                    {'author_id': sender_user.partner_id.id}
                )
                chatter = obj.with_context(
                    mail_create_nosubscribe=True
                ).message_post(**kwargs)
                mail_notification_values = [
                    {
                        'author_id': chatter.author_id.id,
                        'mail_message_id': chatter.id,
                        'res_partner_id': chatter.author_id.id,
                        'sms_number': sender,
                        'notification_type': message.message_type,
                        'is_read': True,
                        'notification_status': 'ready',
                    }
                ]
                self.env['mail.notification'].sudo().create(
                    mail_notification_values
                )
                self.env['connect.settings'].connect_reload_view(
                    res_model
                )
        return message

    @api.model
    def _record_contact_intake(self, params, from_number, to_number):
        if 'whatsapp:' in (params.get('From') or ''):
            channel = 'whatsapp'
        elif int(params.get('NumMedia', '0') or 0) > 0:
            channel = 'mms'
        else:
            channel = 'sms'
        self.env['connect.contact.revocation']._record_intake(
            self.env.company, 'twilio', params.get('MessageSid') or params.get('SmsSid'),
            normalize_destination(from_number), normalize_destination(to_number),
            channel, params.get('Body') or '')

    def client_send(
        self, recipient, sender, body, whatsapp=False
    ):
        try:
            client = self.env['connect.settings'].get_client()
            message = client.messages.create(
                to=(
                    'whatsapp:{}'.format(recipient)
                    if whatsapp
                    else recipient
                ),
                from_=(
                    'whatsapp:{}'.format(sender)
                    if whatsapp
                    else sender
                ),
                body=body,
            )
            if message.error_code:
                if whatsapp:
                    return False
                raise ValidationError(self._provider_refusal(
                    message.error_message or message.error_code))
            logger.info('Message to %s is sent.', recipient)
            return message
        except ContactRefused:
            raise
        except ValidationError:
            raise
        except Exception as error:
            if whatsapp:
                logger.warning(
                    'Unable to send WhatsUp message to "%s"!', recipient
                )
                return False
            raise ValidationError(self._provider_refusal(error)) from error

    def _check_retry_provider(self, provider):
        super()._check_retry_provider(provider)
        if provider and provider != 'twilio' and any(rec.account_sid or rec.messaging_service_sid for rec in self):
            raise ValidationError('Select the original messaging provider before retrying.')

    def action_retry(self):
        if (not any(rec.status == 'failed' for rec in self)
                or self.env['connect.settings']._get_message_provider() != 'twilio'):
            return super().action_retry()
        self._check_retry_provider('twilio')
        for rec in self:
            if rec.status != 'failed':
                continue
            try:
                self.env['connect.message'].send(
                    recipient=rec.to_number,
                    body=rec.body or '',
                    res_id=rec.res_id or None,
                    res_model=rec.res_model or None,
                    outgoing_callerid=rec.from_number or None,
                    whatsapp=rec.message_type == 'WhatsApp',
                )
            except ContactRefused as refusal:
                rec._record_retry_refusal(refusal)
            except ValidationError:
                raise
            except Exception as e:
                logger.exception(
                    'Retry send failed for message %s: %s', rec.id, e
                )
        return True
