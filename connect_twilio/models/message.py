import ast
import logging
from datetime import timedelta

from markupsafe import Markup
from twilio.twiml.messaging_response import MessagingResponse

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain

from odoo.addons.connect.models.contact_revocation import classify
from odoo.addons.connect.tools.concurrency import reraise_if_concurrency_retry
from odoo.addons.connect.tools.contact_contract import (
    TEXT_CHANNELS, ContactRefused, normalize_destination, register_honoured_revocation,
)

from .message_event import ERRORS, ORDER, TERMINAL, UNSUBSCRIBED
from .message_media import MAX_FILES
from .messaging_consent import CONSENT
from .service_delivery import DeliveryBlocked, ie_sender
from .sms_options import segments, sms_options
from .twilio_api import region, request, require_us1
from .whatsapp import address, is_bsuid, is_phone
from .whatsapp_location import inbound_location

_logger = logging.getLogger(__name__)

# Twilio's default opt-out and opt-in keywords, matched as the whole message.
TWILIO_OPTOUT_WORDS = frozenset({'stop', 'stopall', 'unsubscribe', 'cancel', 'end', 'quit'})
TWILIO_OPTIN_WORDS = frozenset({'start', 'yes', 'unstop'})
# Twilio gives up on a delivery 15 seconds after its first attempt. Twice that allows for a slow answer.
REPEAT_WINDOW = timedelta(seconds=30)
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


def _recorded_opt_out(env, request, subject):
    """The opt-out Connect holds for this recipient and sending number. Its own
    sends check that record themselves; Odoo's SMS queue meets it here."""
    account = env['connect.settings'].sudo().get_param('account_sid')
    if not account or not request.e164 or not request.sender:
        return None
    reason = env[CONSENT].sudo().with_context({})._current_reason(
        account, region(env), request.e164, False, request.sender, strict=False)
    return {'reason': reason} if reason else None


register_honoured_revocation(
    'twilio_recorded_opt_out', ('sms_twilio',), TEXT_CHANNELS,
    'messaging_consent', 'same sending number, sms and mms',
    "The opt-out recorded for the sending number, which Connect's own sends refuse",
    _recorded_opt_out)


class ConnectMessage(models.Model):
    _inherit = 'connect.message'

    message_sid = fields.Char('Message SID', help='Identifier the carrier gave the message.')
    account_sid = fields.Char('Account SID', readonly=True,
        help='Twilio account the message went through.')
    twilio_message_region = fields.Selection(
        [('us1', 'US1'), ('ie1', 'IE1'), ('au1', 'AU1')], 'Messaging region', readonly=True, copy=False)
    messaging_service_sid = fields.Char('Messaging Service SID', readonly=True,
        help='Twilio messaging service the message went through.')
    twilio_opt_out_type = fields.Selection([('START', 'START'), ('STOP', 'STOP'), ('HELP', 'HELP')],
                                             'Opt-out keyword', readonly=True, copy=False)
    twilio_content_sid = fields.Char('Content SID', readonly=True)
    twilio_content_variables = fields.Text('Content variables', readonly=True)
    twilio_external_user_id = fields.Char('External user ID', readonly=True)
    twilio_parent_external_user_id = fields.Char('Parent external user ID', readonly=True)
    twilio_call_request = fields.Boolean(readonly=True)
    twilio_wa_registration = fields.Char(readonly=True, copy=False, groups='connect.group_admin')
    twilio_identity_verified = fields.Boolean(readonly=True, copy=False)
    twilio_retried = fields.Boolean('Retried', readonly=True, copy=False)
    twilio_wa_hidden = fields.Boolean('WhatsApp number hidden', compute='_compute_call_permission')
    twilio_call_permission = fields.Selection([
        ('unknown', 'Not requested'), ('accepted', 'Allowed'),
        ('rejected', 'Declined'), ('expired', 'Expired'),
    ], string='WhatsApp calling', compute='_compute_call_permission')

    @api.depends('account_sid', 'direction', 'from_number', 'to_number', 'message_type')
    def _compute_call_permission(self):
        for msg in self:
            state = False
            msg.twilio_wa_hidden = False
            if msg.account_sid and msg.message_type == 'WhatsApp':
                pair = (msg.from_number, msg.to_number)
                if msg.direction == 'incoming':
                    pair = pair[::-1]
                msg.twilio_wa_hidden = not is_phone(pair[1])
                if not msg.twilio_wa_hidden:
                    state = self.env['connect.twilio.whatsapp.permission']._state(msg.account_sid, *pair)
            msg.twilio_call_permission = state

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
        if not self.env.su and self.env.user != self.env.ref('connect.user_connect_webhook'):
            raise AccessError('Only the webhook can receive provider messages.')
        return self._receive_twilio(params)

    @api.model
    def _receive_twilio(self, params, verified=False, recovered_at=None):
        response = str(MessagingResponse())
        account = params.get('AccountSid')
        sid = params.get('MessageSid') or params.get('SmsSid')
        if not account or account != self.env['connect.settings'].get_param('account_sid') or not sid:
            return response
        events = self.env['connect.twilio.message.event'].sudo()
        if (params.get('MessageStatus') or params.get('SmsStatus')) != 'received':
            events._ingest(params, verified=verified)
            return response
        sender = params.get('From') or ''
        recipient = params.get('To') or ''
        if not sender or not recipient:
            return response
        event = events._claim(account, sid, 'received')
        if not event:
            return response
        event.processed = True
        # Twilio repeats a delivery Odoo could not take, so an old START can arrive after the STOP that followed it.
        overtaken = not recovered_at and self._twilio_step(
            sid, 'order', self._twilio_start_overtaken, account, sid, params)
        if not overtaken:
            self._twilio_step(sid, 'contact intake', self._record_contact_intake, params, sender, recipient)
        messages = self.sudo()
        if messages.search_count([('message_sid', '=', sid), ('account_sid', 'in', [False, account])]):
            return response
        arrival = event, params, account, sid, verified, recovered_at, overtaken
        if not self._twilio_step(sid, 'receipt', self._twilio_store_text, *arrival):
            self._twilio_store_bare(*arrival)
        return response

    @api.model
    def _twilio_foreign_region(self, selected, *addresses, plain=True):
        """Whether a text cannot belong to the region now in use: an old route may still deliver after a change."""
        return selected == 'au1' or selected == 'ie1' and not (plain and all(map(ie_sender, addresses)))

    @api.model
    def _twilio_store_bare(self, event, params, account, sid, verified, recovered_at, overtaken):
        """Keep a text that could not be received in full, for an administrator, with its opt-out."""
        messages = self.sudo()
        sender, recipient = params['From'], params['To']
        kind = next((kind for prefix, kind in (('whatsapp:', 'WhatsApp'), ('rcs:', 'RCS'))
                     if sender.startswith(prefix) or recipient.startswith(prefix)), False)
        count = str(params.get('NumMedia', 0))
        count = min(int(count), MAX_FILES) if count.isdecimal() and len(count) <= 3 else 0
        selected = region(self.env)
        foreign = self._twilio_foreign_region(selected, sender, recipient, plain=not kind and not count)
        message = messages.create({
            'message_sid': sid, 'account_sid': account, 'messaging_service_sid': params.get('MessagingServiceSid'),
            'from_number': sender.split(':', 1)[-1],
            'to_number': recipient if kind == 'RCS' else recipient.split(':', 1)[-1],
            'body': (params.get('Body') or '').replace('\0', ''), 'num_media': count,
            'message_type': kind or ('mms' if count else 'sms'),
            'status': 'received', 'twilio_unmatched': True, 'twilio_company_id': messages.env.company.id,
            'twilio_message_region': False if foreign else selected,
            'twilio_verified_arrival': bool(verified and not recovered_at and not foreign),
            'twilio_received_at': recovered_at or fields.Datetime.now()})
        self.env.flush_all()
        if (verified or recovered_at) and kind != 'WhatsApp' and not foreign and not overtaken:
            messages._twilio_step(sid, 'consent', message._twilio_consent, event, params, recovered_at)
        if not recovered_at:
            messages._twilio_step(sid, 'notice', message._twilio_tell_held)

    @api.model
    def _twilio_start_overtaken(self, account, sid, params):
        """Whether this START was sent before a STOP that is already recorded.

        Twilio repeats a delivery within seconds and does not date it, so only a
        START right behind a STOP is looked up. Unanswered, the STOP stands.
        """
        if params.get('OptOutType') != 'START' and classify(params.get('Body'))[0] != 'restore':
            return False
        lines = Domain('to_number', 'in', [params['To'], params['To'].split(':', 1)[-1]])
        if params.get('MessagingServiceSid'):
            lines |= Domain('messaging_service_sid', '=', params['MessagingServiceSid'])
        recent = self.sudo().search(lines & Domain([
            ('account_sid', '=', account), ('direction', '=', 'incoming'), ('message_sid', '!=', sid),
            ('from_number', '=', params['From'].split(':', 1)[-1]),
            ('twilio_received_at', '>', fields.Datetime.now() - REPEAT_WINDOW)]))
        stops = recent.filtered(lambda msg: msg.twilio_opt_out_type == 'STOP' or classify(msg.body)[0] == 'revoke')
        if not stops:
            return False
        try:
            client = self.env['connect.settings'].sudo().get_client()
            # Either text may arrive late, so compare when each was sent.
            sent, *others = [request('message', client.messages(key).fetch).date_created
                             for key in [sid, *stops.mapped('message_sid')]]
            return sent <= max(others)
        except Exception as exc:
            _logger.warning('Twilio message %s: its time is unknown (%s), so the earlier STOP stands',
                            sid, type(exc).__name__)
            return True

    @api.model
    def _twilio_store_text(self, event, params, account, sid, verified, recovered_at, overtaken):
        """Store a text on its record and act on it. True once it is stored."""
        messages = self.sudo()
        sender, recipient = params['From'], params['To']
        rcs = sender.startswith('rcs:') or recipient.startswith('rcs:')
        service_sid = params.get('MessagingServiceSid')
        route = False
        if verified or recovered_at:
            if rcs:
                route = messages._incoming_rcs_service(account, service_sid, recipient)
            else:
                route = messages._incoming_service(account, service_sid)
        if route:
            messages = messages.with_company(route.company_id)
        whatsapp = not rcs and sender.startswith('whatsapp:')
        count = str(params.get('NumMedia', 0))
        count = min(int(count), MAX_FILES) if count.isdecimal() and len(count) <= 3 else 0
        values = self.get_receive_message_values(dict(params, NumMedia=count))
        values.update(twilio_company_id=messages.env.company.id,
                      twilio_service_name=route.friendly_name if route else False,
                      twilio_verified_arrival=bool(verified and not recovered_at),
                      twilio_received_at=recovered_at or fields.Datetime.now())
        values.update(message_sid=sid, account_sid=account, twilio_message_region=region(self.env), status='received',
                      messaging_service_sid=service_sid)
        if rcs:
            sender = sender.removeprefix('rcs:')
            values.update(message_type='RCS', from_number=sender, to_number=recipient,
                          twilio_delivery_channel='rcs' if route else False,
                          messaging_service_sid=route.sid if route else False)
        if verified and not (rcs or whatsapp or count):
            values['twilio_num_segments'] = segments(params.get('NumSegments'))
        selected = values['twilio_message_region']
        if self._twilio_foreign_region(selected, sender, recipient, plain=not (rcs or whatsapp or count)):
            # Only an admin may see these. Never infer a customer, consent or a region.
            values.update(twilio_unmatched=True, twilio_verified_arrival=False, twilio_message_region=False)
            if whatsapp:
                values['message_type'] = 'WhatsApp'
                inbound_location(messages.env, values, params, False)
            messages._twilio_step(sid, 'notice', messages.create(values)._twilio_tell_held)
            return True
        if (rcs and route or whatsapp) and verified and not recovered_at:
            values.update(messages._twilio_buttons(params))
            if not values.get('body') and values.get('twilio_button_text'):
                values['body'] = values['twilio_button_text']
        if whatsapp:
            sender, recipient = address(sender), address(recipient)
            registration = self.env['connect.whatsapp_sender']._registration(account, recipient)
            values.update(message_type='WhatsApp', from_number=sender, to_number=recipient,
                          twilio_wa_registration=registration.sid,
                          twilio_external_user_id=address(params.get('ExternalUserId')) or False,
                          twilio_parent_external_user_id=address(params.get('ParentExternalUserId')) or False)
        # Only a trusted pairing may connect a BSUID and a phone, never their digits.
        opaque = whatsapp and not is_phone(sender)
        original_sid = next((v for k, v in params.items() if k.lower() == 'originalrepliedmessagesid'), None)
        kinds = ['WhatsApp'] if whatsapp else ['RCS'] if rcs else ['sms', 'mms', 'RCS']
        domain = [('account_sid', '=', account), ('direction', '=', 'outgoing'),
                  ('from_number', '=', recipient), ('message_type', 'in', kinds)]
        # Signed SIDs can reconcile old receipts, but a new conversation
        # must not inherit another region's phone-number history.
        domain.append(('twilio_message_region', 'in', [False, 'us1'] if selected == 'us1' else [selected]))
        addresses, previous = ({sender}, [])
        if rcs and (not route or not is_phone(sender) or params['From'] != 'rcs:' + sender):
            addresses = set()
        if whatsapp:
            # A text that names no registration is known by its account and numbers alone.
            domain.append(('twilio_wa_registration', 'in', [False, registration.sid]))
            if registration.status == 'REMOVED':
                addresses = set()
            else:
                addresses, previous = messages._twilio_identity_scope(values, verified and not recovered_at)
        if route:
            scope = [('twilio_company_id', 'in', [False, route.company_id.id]),
                     ('messaging_service_sid', 'in', [False, route.sid])]
            domain += scope
            if previous:
                previous += scope
        domain.append(('to_number', 'in', list(addresses)))
        found = dict(values)
        matched = addresses and messages._twilio_step(
            sid, 'match', messages._twilio_conversation, found, domain, original_sid, opaque, previous,
            routed=bool(route))
        if matched:
            values = found
        else:
            values.update(twilio_unmatched=True, parent_message=False, partner=False)
        if whatsapp:
            known = (registration and not registration.no_sync and registration.status == 'ONLINE'
                     and (not service_sid or route))
            inbound_location(messages.env, values, params, verified and not recovered_at and known)
        message = messages.create(values)
        self.env.flush_all()
        # The text is stored. Nothing that follows may take it, or its opt-out, away again.
        if (verified or recovered_at) and not whatsapp and not overtaken:
            messages._twilio_step(sid, 'consent', message._twilio_consent, event, params, recovered_at)
        if verified and whatsapp and not recovered_at and addresses:
            messages._twilio_step(sid, 'calling permission', self.env[
                'connect.twilio.whatsapp.permission'].sudo()._record_reply, message, params)
        if matched and not message.res_id and not opaque:
            messages._twilio_step(sid, 'route', message._twilio_route_inbound)
        message._twilio_post()
        if message.twilio_unmatched and not recovered_at:
            messages._twilio_step(sid, 'notice', message._twilio_tell_held)
        return True

    @api.model
    def _twilio_step(self, sid, label, step, *args, **kwargs):
        """Run one step of an incoming text. Its failure undoes that step alone and is logged."""
        try:
            with self.env.cr.savepoint():
                return step(*args, **kwargs)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            _logger.warning('Twilio message %s: the %s step failed with %s', sid, label, type(exc).__name__)
            return False

    def _twilio_consent(self, event, params, recovered_at):
        keyword = self.env['connect.twilio.messaging.consent'].sudo().with_context({})._inbound(
            self, params, recovered_at=recovered_at)
        if keyword:
            event.keep_decision = keyword != 'HELP'
            self.twilio_opt_out_type = keyword

    @api.model
    def _record_contact_intake(self, params, from_number, to_number):
        from_number = from_number.split(':', 1)[-1]
        to_number = to_number.split(':', 1)[-1]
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

    def _twilio_route_inbound(self):
        config = self.env['connect.twilio.message_configuration'].search(
            [('number.phone_number', '=', self.to_number),
             ('number.twilio_account_sid', 'in', [False, self.account_sid])], order='id', limit=1)
        model = config.destination or 'res.partner'
        if model not in self.env:
            return
        foreign = False
        try:
            with self.env.cr.savepoint():
                defaults = dict(ast.literal_eval(config.default_values or '{}'))
                if not self._twilio_route_safe(model, defaults):
                    self.twilio_unmatched = True
                    return
                records = self.env[model].with_company(self.twilio_company_id).with_context(mail_create_nosubscribe=True)
                target = records.create_record_from_message(self, default_values=defaults)
                if not target:
                    return
                if 'company_id' in target and target.company_id and target.company_id != self.twilio_company_id:
                    foreign = True
                    raise ValidationError('Review the destination company.')
                values = {'res_model': model, 'res_id': target.id}
                if model == 'res.partner' and not self.partner:
                    values['partner'] = target.id
                self.write(values)
        except Exception as exc:
            reraise_if_concurrency_retry(exc)
            self.twilio_unmatched = foreign
            _logger.warning('Could not route Twilio message %s to %s', self.id, model)

    def _twilio_route_safe(self, model, defaults):
        return not defaults.get('company_id') or defaults['company_id'] == self.twilio_company_id.id

    def _twilio_post(self, note=None):
        """A missing discussion thread must not roll back an accepted send."""
        if self.twilio_unmatched or not self.res_model or not self.res_id or self.res_model not in self.env:
            return
        try:
            with self.env.cr.savepoint():
                obj = self.env[self.res_model].browse(self.res_id).exists()
                if not obj or not hasattr(obj, 'message_post'):
                    return
                incoming = self.direction == 'incoming'
                author = self.partner if incoming else self.sender_user.partner_id
                body = Markup('<div>%s</div>') % (note or self.body or '')
                label = _('Media in Connect') if incoming and self.media_ids else _('Message')
                body += Markup('<small><a href="/web#id=%s&amp;model=connect.message&amp;view_type=form">'
                               '%s</a></small>') % (self.id, label)
                kind = self.message_type if self.message_type in ('RCS', 'WhatsApp') else 'sms'
                chatter = obj.with_context(mail_create_nosubscribe=True).message_post(
                    body=body, subtype_xmlid='mail.mt_comment' if incoming else 'mail.mt_note',
                    message_type=kind, author_id=(self.env.ref('connect.user_connect_webhook').partner_id.id
                                                 if note else author.id))
                chatter.connect_message = self
                if not incoming and not note:
                    self.env['mail.notification'].create({
                        'author_id': author.id, 'mail_message_id': chatter.id,
                        'res_partner_id': author.id, 'sms_number': self.from_number,
                        'notification_type': kind, 'is_read': True, 'notification_status': 'ready',
                    })
                self.env['connect.settings'].connect_reload_view(self.res_model)
        except Exception:
            _logger.warning('Could not post Twilio message %s to chatter', self.id)

    def _apply_twilio_status(self, status, code, detail, *, verified=False):
        self.ensure_one()
        current = self.status
        if (current in TERMINAL or (current == 'delivered' and status != 'read')
                or (status in ORDER and ORDER[status] <= ORDER.get(current, 0))):
            return
        failed = status in ERRORS
        if failed and str(code) == '21610':
            detail = UNSUBSCRIBED
        self.write({'status': status, 'has_error': failed,
                    'error_code': code if failed else False, 'error_message': detail if failed else False})
        if verified and failed and str(code) == '21610':
            self.env['connect.twilio.messaging.consent'].sudo().with_context({})._rejected(self)
        if self.message_type == 'WhatsApp' and (failed or status == 'read'):
            self._twilio_post('WhatsApp delivery failed.' if failed else 'WhatsApp message read.')
        self.env['connect.settings'].connect_reload_view('connect.message')

    def send(self, recipient, body, res_id=None, res_model=None, outgoing_callerid=None, **kwargs):
        provider = self.env['connect.settings']._get_message_provider()
        if 'twilio_location' in kwargs and (provider != 'twilio' or kwargs.get('whatsapp') is not True):
            raise ValidationError('Location sharing requires Twilio WhatsApp.')
        if provider != 'twilio':
            if kwargs.get('twilio_discard_body') or kwargs.get('twilio_obfuscate_phone'):
                raise ValidationError('Reopen the SMS composer to check the provider and privacy choices.')
            return super().send(recipient, body, res_id=res_id, res_model=res_model,
                                outgoing_callerid=outgoing_callerid, **kwargs)
        if isinstance(recipient, str) and not kwargs.get('whatsapp'):
            contact = self.env['res.partner'].browse(res_id if res_model == 'res.partner' else False).exists()
            recipient = self.env['connect.user'].text_recipient(
                recipient, contact, outgoing_callerid or self.env.user.connect_user.twilio_outgoing_callerid.number)
        options = sms_options(self, recipient, kwargs)
        if kwargs.get('twilio_rcs'):
            if kwargs.get('whatsapp') or kwargs.get('twilio_rcs') is not True:
                raise ValidationError('Choose a single delivery channel.')
            return self._twilio_send(
                recipient, False, body, res_model, res_id, rcs=True, content_sid=kwargs.get('content_sid'),
                content_variables=kwargs.get('content_variables'), composer_id=kwargs.get('twilio_composer_id'),
                send_at=kwargs.get('twilio_send_at'), feedback=kwargs.get('twilio_feedback', False),
                shorten=kwargs.get('twilio_shorten_urls', False), rcs_expected=kwargs.get('twilio_rcs_expected'),
                content_expected=kwargs.get('twilio_rcs_content'))
        whatsapp = kwargs.get('whatsapp')
        if whatsapp or whatsapp is None:
            # WhatsApp first with a fall back to SMS, unless the caller names the channel.
            senders = self.env['connect.whatsapp_sender']
            sender = (senders.search([('number', '=', outgoing_callerid)], limit=1)
                      if outgoing_callerid else senders.get_default_sender())
            if sender and whatsapp is None:
                self._twilio_refuse_opted_out(
                    recipient, outgoing_callerid or self.env.user.connect_user.twilio_outgoing_callerid.number)
            try:
                if not sender:
                    raise ValidationError(_('The WhatsApp sender is unavailable.'))
                return sender.send_whatsapp(recipient, body, res_model=res_model, res_id=res_id,
                                            content_sid=kwargs.get('content_sid'),
                                            content_variables=kwargs.get('content_variables'),
                                            composer_id=kwargs.get('twilio_composer_id'),
                                            send_at=kwargs.get('twilio_send_at'),
                                            shorten=kwargs.get('twilio_shorten_urls', False),
                                            location=kwargs.get('twilio_location'))
            except ContactRefused:
                raise
            except ValidationError:
                if whatsapp:
                    raise
                _logger.info('WhatsApp unavailable; sending the text as SMS instead.')
        sender = outgoing_callerid or self.env.user.connect_user.twilio_outgoing_callerid.number
        return self._twilio_send(
            recipient, sender, body, res_model, res_id, composer_id=kwargs.get('twilio_composer_id'),
            sms=options,
            send_at=kwargs.get('twilio_send_at'), feedback=kwargs.get('twilio_feedback', False),
            shorten=kwargs.get('twilio_shorten_urls', False))

    def _twilio_refuse_opted_out(self, recipient, sender):
        """A person who opted out of our texts is not reached by WhatsApp instead, unless WhatsApp was chosen."""
        settings = self.env['connect.settings'].sudo()
        service = settings._delivery_service(False)
        reason = self.env[CONSENT].sudo().with_context({})._current_reason(
            settings.get_param('account_sid'), region(self.env), recipient,
            service.sid if service else False, sender, strict=False)
        if reason:
            raise DeliveryBlocked(reason)

    def _twilio_same_region(self):
        self.ensure_one()
        selected = region(self.env)
        if selected == 'au1' or self.twilio_message_region and self.twilio_message_region != selected:
            return False
        if selected == 'ie1':
            return (self.message_type == 'sms' and not self.num_media and not self.twilio_send_at
                    and (self.twilio_message_region == 'ie1'
                         or ie_sender(self.from_number) and ie_sender(self.to_number)))
        return True

    def _twilio_reply_sender(self):
        self.ensure_one()
        require_us1(self.env, 'WhatsApp')
        if not self._twilio_same_region():
            raise ValidationError('Select the original Twilio region to reply.')
        if not self._twilio_can_read_files() or self.twilio_unmatched:
            raise AccessError('Check access to the message and its linked document before replying.')
        if not (is_phone(self.from_number) or is_bsuid(self.from_number)):
            raise ValidationError('The WhatsApp address is invalid.')
        if (self.twilio_deleted or self.message_type != 'WhatsApp' or self.direction != 'incoming' or not self.account_sid
                or self.account_sid != self.env['connect.settings'].get_param('account_sid')):
            raise ValidationError('Open an incoming WhatsApp message from the current Twilio account.')
        sender = self.env['connect.whatsapp_sender'].search([
            ('number', '=', self.to_number), ('twilio_account_sid', 'in', [False, self.account_sid]),
            ('no_sync', '=', False), ('status', '=', 'ONLINE')], limit=1)
        if not sender or self.sudo().twilio_wa_registration != sender.sid:
            raise ValidationError('The original WhatsApp sender is unavailable.')
        return sender

    def action_twilio_reply(self):
        sender = self._twilio_reply_sender()
        return {
            'type': 'ir.actions.act_window', 'name': 'Reply via WhatsApp',
            'res_model': 'connect.whatsapp_composer', 'view_mode': 'form', 'target': 'new',
            'context': {'default_phone': self.from_number, 'default_whatsapp_sender_id': sender.id,
                        'default_res_model': self.res_model, 'default_res_id': self.res_id},
        }

    @api.model
    def action_twilio_chatter_reply(self, mail_id):
        mail = self.env['mail.message'].browse(mail_id).exists()
        mail.ensure_one()
        mail.check_access('read')
        message = mail.connect_message
        if not message or message.res_model != mail.model or message.res_id != mail.res_id:
            raise ValidationError('Open the original incoming Twilio message to reply.')
        if message.account_sid and message.message_type in ('sms', 'mms'):
            numbers = mail.get_message_numbers(mail.id)
            return {
                'type': 'ir.actions.act_window', 'name': 'Reply via SMS',
                'res_model': 'sms.composer', 'view_mode': 'form', 'target': 'new',
                'context': {'default_res_model': message.res_model, 'default_res_id': message.res_id,
                            'default_composition_mode': 'comment',
                            'default_recipient_single_number_itf': numbers['from_number'],
                            'default_outgoing_callerid': numbers['to_number'],
                            'default_twilio_sms_expected': self.env['sms.composer']._sms_route_revision()},
            }
        if message.message_type == 'RCS':
            return message.action_twilio_rcs_reply()
        return message.action_twilio_reply()

    def action_twilio_request_contact(self):
        action = self.action_twilio_reply()
        if not self.twilio_wa_hidden:
            raise ValidationError('This customer already shared a phone number.')
        return self._twilio_request_action(action, contact=True)

    def action_twilio_request_permission(self):
        action = self.action_twilio_reply()
        if self.twilio_wa_hidden:
            raise ValidationError('Ask for the phone number before requesting calling permission.')
        return self._twilio_request_action(action, contact=False)

    def _twilio_request_action(self, action, contact):
        kind = 'is_contact_request' if contact else 'is_call_request'
        ctx = action['context']
        choices = self.env['connect.message_content_template'].search([
            (kind, '=', True), ('twilio_account_sid', 'in', [False, self.account_sid]), ('sid', '!=', False), ('status', 'in', ['unsubmitted', 'approved']),
            ('sender_id', 'in', [False, ctx['default_whatsapp_sender_id']]),
            ('model_name', 'in', [False, self.res_model])], order='sender_id desc, id')
        name = 'request_contact_info' if contact else 'voice_call_request'
        preferred = self.env.ref('connect_twilio.' + name, raise_if_not_found=False)
        template = preferred if preferred and preferred in choices else choices[:1]
        if template:
            ctx.update(default_content_template_id=template.id, default_body=template.body)
        elif contact:
            ctx['default_body'] = 'Please share your phone number, including the country code.'
        else:
            raise ValidationError('Ask an administrator to create the voice_call_request template in Twilio.')
        action['name'] = 'Request contact info' if contact else 'Request calling permission'
        return action

    def action_twilio_whatsapp_call(self):
        self._twilio_reply_sender()
        settings = self.env['connect.settings']
        if settings._get_originate_provider() != 'twilio':
            raise ValidationError('Select Twilio as your calling provider before calling via WhatsApp.')
        settings.originate_call(self.from_number, res_model=self.res_model, res_id=self.res_id,
                                whatsapp_call=True, twilio_message_id=self.id)
        return True

    @api.model
    def _check_composer_provider(self, wizard, provider):
        super()._check_composer_provider(wizard, provider)
        wizard._check_twilio_draft(provider)

    def _check_retry_provider(self, provider):
        super()._check_retry_provider(provider)
        if provider and provider != 'twilio' and any(rec.account_sid or rec.messaging_service_sid for rec in self):
            raise ValidationError('Select the original messaging provider before retrying.')

    def action_retry(self):
        if not any(rec.status in ERRORS for rec in self):
            return super().action_retry()
        provider = self.env['connect.settings']._get_message_provider()
        if provider != 'twilio':
            if any(rec.account_sid or rec.messaging_service_sid for rec in self):
                self._check_retry_provider(provider)
            return super().action_retry()
        self._check_retry_provider('twilio')
        self.ensure_one()
        account = self.env['connect.settings'].get_param('account_sid')
        if self.account_sid and self.account_sid != account:
            raise ValidationError('Select the original Twilio account before retrying.')
        if not self._twilio_same_region():
            raise ValidationError('Select the original Twilio region before retrying.')
        if self.account_sid and not self.twilio_message_region and region(self.env) == 'ie1':
            raise ValidationError('Refresh the original message in IE1 before retrying.')
        if self.twilio_deleted or (self.account_sid and not self._twilio_can_read_files()):
            raise ValidationError('Check the message and its linked document before retrying.')
        if self.error_code == '21610':
            raise ValidationError(UNSUBSCRIBED)
        if self.twilio_has_location:
            raise ValidationError('Open a new WhatsApp message and confirm the location again.')
        if self.direction != 'outgoing' or (self.num_media and not self.twilio_content_sid):
            raise ValidationError('Only outgoing text and template messages can be retried here.')
        if self.account_sid:
            if not self.twilio_own_send:
                raise AccessError('Only the sender or a Connect administrator can retry this message.')
            if self.twilio_send_at:
                raise ValidationError('Open a new composer and choose a new time for this scheduled message.')
            if self.message_type == 'WhatsApp':
                registration = self.env['connect.whatsapp_sender']._registration(account, self.from_number)
                original = self.sudo().twilio_wa_registration
                if original and original != registration.sid:
                    raise ValidationError('The WhatsApp sender registration changed. Open a new message.')
            self._check_retry_service()
            # A second RPC must see the retry marker before it can submit.
            # A concurrent update restarts the transaction in Odoo.
            self._twilio_lock()
            if self.twilio_retried:
                raise ValidationError('This message was retried. Check the latest receipt before sending again.')
        try:
            self.env['connect.message'].send(
                recipient=self.to_number, body=self.body or '', res_id=self.res_id or None,
                res_model=self.res_model or None, outgoing_callerid=self.from_number,
                whatsapp=self.message_type == 'WhatsApp', content_sid=self.twilio_content_sid,
                content_variables=self.twilio_content_variables, twilio_feedback=bool(self.twilio_feedback),
                twilio_shorten_urls=bool(self.twilio_shorten_urls), twilio_rcs=self.message_type == 'RCS',
                twilio_validity_period=self.twilio_validity_period, twilio_smart_encoding=self.twilio_smart_encoding,
                twilio_as_mms=self.twilio_as_mms, _twilio_previous_sms=self,
                twilio_discard_body=self.twilio_discard_body, twilio_obfuscate_phone=self.twilio_obfuscate_phone,
                twilio_rcs_expected=self.sudo().twilio_rcs_route, twilio_rcs_content=self.sudo().twilio_rcs_content)
        except ContactRefused as refusal:
            self._record_retry_refusal(refusal)
            return True
        if self.account_sid:
            self.sudo().twilio_retried = True
        return True
