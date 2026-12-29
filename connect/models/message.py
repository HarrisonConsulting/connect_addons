import logging

import phonenumbers
from markupsafe import Markup
from phonenumbers import parse, format_number, PhoneNumberFormat

from odoo import Command, _, models, fields, api, SUPERUSER_ID
from odoo.exceptions import ValidationError, UserError
from odoo.fields import Domain
from odoo.tools import mail

from ..tools.contact_contract import get_code
from .media_fetch import INLINE_IMAGE_TYPES
from .media_html import (
    audio_player, download_link, image_link, placeholder, video_player)

logger = logging.getLogger(__name__)

mail.safe_attrs = mail.safe_attrs | frozenset(['controls'])


class ConnectMessage(models.Model):
    _name = 'connect.message'
    _description = 'Message'
    _order = 'create_date DESC'

    name = fields.Char(string='Name', compute='_compute_name', help='Message label built from its parties.')
    message_sid = fields.Char('Message SID', help='Identifier the carrier gave the message.')
    from_number = fields.Char('From', required=True, help='Number the message was sent from.')
    to_number = fields.Char('To', required=True, help='Number the message was sent to.')
    body = fields.Text('Message Body', help='Text of the message.')
    num_media = fields.Integer('Number of Media Items', default=0,
        help='Number of pictures or files attached to the message.')
    message_type = fields.Char(readonly=True, help='Channel the message used, such as SMS or WhatsApp.')
    status = fields.Char(readonly=True, default='draft', help='Delivery status the carrier reported.')
    direction = fields.Selection([
        ('incoming', 'Incoming'),
        ('outgoing', 'Outgoing'),
    ], compute='_compute_direction', store=True, readonly=True,
        help='Whether the message came in or went out.')
    direction_display = fields.Html(compute='_compute_direction_display', sanitize=False,
        help='Direction shown as an icon.')
    status_display = fields.Html(compute='_compute_status_display', sanitize=False,
        help='Delivery status shown as a badge.')
    sender_user = fields.Many2one('res.users', string='Sender User', ondelete='set null', readonly=True,
        help='User who sent the message.')
    sender_user_img = fields.Binary(related='sender_user.image_1920')
    partner = fields.Many2one('res.partner', ondelete='set null', help='Contact the message is linked to.')
    partner_img = fields.Binary(related='partner.image_1920', string='Partner Image')
    from_city = fields.Char('From City', help='City the carrier reported for the sender.')
    from_state = fields.Char('From State', help='State the carrier reported for the sender.')
    from_zip = fields.Char('From ZIP', help='Postal code the carrier reported for the sender.')
    from_country = fields.Char('From Country', help='Country the carrier reported for the sender.')
    has_error = fields.Boolean(index=True, help='Set when the carrier reported an error for this message.')
    error_code = fields.Char(help='Error code the carrier reported.')
    error_message = fields.Char(help='Error message the carrier reported.')
    contact_refused = fields.Boolean(
        compute='_compute_contact_refused',
        help='The contact gate refused this message. It is not offered for sending again.')
    res_model = fields.Char(help='Model of the record the message was sent from.')
    res_id = fields.Integer(help='Id of the record the message was sent from.')
    ref = fields.Reference(selection='_reference_models', string="Reference", compute='_compute_ref', store=True,
        help='Record the message was sent from.')
    parent_message = fields.Many2one('connect.message', string='In Reply To', readonly=True,
        help='Message this one replies to.')
    media_ids = fields.One2many(
        'connect.message.media', 'message_id', string='Media',
        help='Attachments sent with this message, kept in our archive.',
    )
    media_widget = fields.Html(
        compute='_get_media_widget', string='Media Preview', sanitize=False,
        help='The attachments rendered from our own media route.',
    )

    preview = fields.Char(
        compute='_compute_preview', string='Message',
        help='The message text, or what the attachment is when there is no text.',
    )

    @api.depends('body', 'media_ids.content_type')
    def _compute_preview(self):
        for rec in self:
            rec.preview = rec._preview_text()

    def _preview_text(self):
        """The text shown for this message in a list, kanban card or search."""
        self.ensure_one()
        if self.body:
            return self.body[:200]
        if not self.media_ids:
            return ''
        kinds = {
            (media.content_type or '').split('/')[0].lower()
            for media in self.media_ids}
        if kinds == {'image'}:
            return _('Photo')
        if kinds == {'audio'}:
            return _('Voice message')
        if kinds == {'video'}:
            return _('Video')
        return _('Attachment')

    @api.depends('media_ids.content_type')
    def _get_media_widget(self):
        for rec in self:
            parts = []
            for media in rec.media_ids.sorted(lambda m: (m.sequence, m.id)):
                # Every src and href is our own route, never a carrier host:
                # the carrier copy is deleted and the type is sender-chosen.
                path = '/connect/message/media/{}'.format(media.id)
                served = media._served_type()
                if media.provider_delete_error and not media._archive_available():
                    parts.append(placeholder(
                        _('Media unavailable: %s', media.provider_delete_error), 'danger'))
                elif served in INLINE_IMAGE_TYPES:
                    parts.append(image_link(path))
                elif served.startswith('audio/'):
                    parts.append(audio_player(path, served))
                elif served.startswith('video/'):
                    parts.append(video_player(path, served))
                else:
                    parts.append(download_link(path, _('Download media')))
            rec.media_widget = Markup('<br/>').join(parts)

    def unlink(self):
        # The database cascade removes media rows without the ORM, which would
        # leave their archived files behind.
        self.media_ids.unlink()
        return super().unlink()

    @api.model
    def _reference_models(self):
        return [(model.model, model.name) for model in self.env['ir.model'].sudo().search([])]

    @api.depends('res_model', 'res_id')
    def _compute_ref(self):
        for rec in self:
            if rec.res_model and rec.res_id:
                try:
                    rec.ref = self.env[rec.res_model].browse(rec.res_id)
                except Exception:
                    rec.ref = False
            else:
                rec.ref = False

    @api.depends('status', 'sender_user', 'from_number')
    def _compute_direction(self):
        own_numbers = None
        for rec in self:
            if rec.sender_user:
                rec.direction = 'outgoing'
            elif rec.status == 'received':
                rec.direction = 'incoming'
            else:
                if own_numbers is None:
                    own_numbers = self._own_numbers()
                rec.direction = 'outgoing' if rec.from_number in own_numbers else 'incoming'

    @api.model
    def _own_numbers(self):
        """Numbers and senders this database sends from, across every
        installed provider."""
        return set(self._own_lines())

    @api.model
    def _own_lines(self):
        """The lines this database sends from, as {number: provider}, where
        provider is that module's message_provider key on connect.user.
        Provider modules add theirs to super()'s mapping."""
        return {}

    @api.model
    def _held_domain(self):
        """Messages only administrators may see, until one settles whose they are.
        Provider modules add theirs to super()'s domain."""
        return Domain.FALSE

    def _owner_company(self):
        """The one company whose people may read this message; empty when any company's may."""
        self.ensure_one()
        return self.env['res.company']

    def _access_changed(self):
        """Hook a provider module calls once who may read these messages has changed."""

    @api.depends('direction')
    def _compute_direction_display(self):
        for rec in self:
            if rec.direction == 'incoming':
                rec.direction_display = '<span class="fa fa-arrow-down p-1"/>'
            elif rec.direction == 'outgoing':
                rec.direction_display = '<span class="fa fa-arrow-up p-1"/>'
            else:
                rec.direction_display = ''

    @api.depends('status')
    def _compute_status_display(self):
        for rec in self:
            s = (rec.status or '').lower()
            icon = ''
            if s in ('sent', 'sending'):
                icon = 'paper-plane'
            elif s in ('delivered', 'read', 'received'):
                icon = 'check-circle'
            elif s in ('queued', 'deferred'):
                icon = 'clock-o'
            elif s in ('failed', 'undeliverable', 'error'):
                icon = 'times-circle'
            elif s in ('draft',):
                icon = 'pencil-square-o'
            rec.status_display = f'<span class="fa fa-{icon}"/>' if icon else ''

    @staticmethod
    def _format_phone_number(number):
        try:
            if number:
                parsed_number = parse(number, None)
                return format_number(parsed_number, PhoneNumberFormat.INTERNATIONAL)
        except phonenumbers.phonenumberutil.NumberParseException:
            return number
        return number

    @api.model_create_multi
    def create(self, vals_list):
        res = super().create(vals_list)
        for record in res:
            if not record.message_type:
                record.message_type = 'mms' if record.num_media > 0 else 'sms'
        return res

    @api.depends('from_number', 'create_date', 'message_type')
    def _compute_name(self):
        for record in self:
            if record.create_date:
                formatted_number = self._format_phone_number(record.from_number)
                record.name = f"{record.message_type} from {formatted_number} on {record.create_date.strftime('%Y-%m-%d %H:%M:%S')}"
            else:
                record.name = f"New {record.message_type}"

    @api.model
    def _message_partner(self, number, res_model=None, res_id=None, reply_to=None):
        """The contact a message belongs to, which a shared number cannot decide.

        A contact the text was sent from is the contact. Any other source
        record names its contacts and their people: the one of them who holds
        the number wins. Then the contact of the text a reply answers, a
        number only one contact holds, and last the source's only contact.
        """
        Partner = self.env['res.partner']
        source = Partner
        if res_model and res_id and res_model in self.env:
            record = self.env[res_model].sudo().browse(res_id).exists()
            if res_model == 'res.partner':
                if record:
                    return record
            elif record:
                source = record._mail_get_partners()[record.id]
                holders = (source | source.child_ids) & Partner._search_partners_by_number(number)
                if len(holders) == 1:
                    return holders
        if reply_to and reply_to.partner:
            return reply_to.partner
        return Partner.get_partner_by_number(number) or (source if len(source) == 1 else Partner)

    def get_receive_message_values(self, params):
        return {
            'message_sid': params.get('MessageSid'),
            'from_number': params.get('From'),
            'to_number': params.get('To'),
            'body': params.get('Body'),
            'num_media': int(params.get('NumMedia', 0)),
            'from_city': params.get('FromCity'),
            'from_state': params.get('FromState'),
            'from_zip': params.get('FromZip'),
            'from_country': params.get('FromCountry'),
            'status': params.get('SmsStatus'),
            'media_ids': [
                Command.create(media)
                for media in self.env['connect.message.media']._receive_media_values(params)
            ],
        }

    def send(self, recipient, body, res_id=None, res_model=None,
             outgoing_callerid=None, **kwargs):
        """Dispatch outgoing messages to the messaging provider chosen on
        the connect.user (message_provider). With a single provider module
        installed the choice is implicit. Provider modules override this
        method: handle the message when
        connect.settings._get_message_provider() returns their key,
        otherwise fall through to super().
        """
        raise UserError(
            _('No messaging module can handle this message. Install a '
            'messaging module (Twilio, Bird) and select a messaging '
            'provider on the Connect user.'))

    @api.model
    @api.depends('error_code')
    def _compute_contact_refused(self):
        for message in self:
            message.contact_refused = bool(message.error_code and get_code(message.error_code))

    def _provider_refusal(self, error):
        """A short provider reason a person can read on the send dialog."""
        text = getattr(error, 'msg', None) or str(error)
        text = ' '.join(text.split())
        return (text or 'The provider refused the message.')[:500]

    @api.model
    def _check_composer_provider(self, wizard, provider):
        """A composer sends only from a sender its provider offers; a provider adds its own check."""
        wizard.ensure_one()
        if wizard.outgoing_callerid and wizard.outgoing_callerid not in dict(wizard._list_all_numbers()):
            raise ValidationError('Select a sender available from your current messaging provider.')

    def _check_retry_provider(self, provider):
        """A person retries only a message they can read; a provider adds its own check."""
        self.check_access('read')

    def action_retry(self):
        for rec in self:
            if rec.status != 'failed':
                continue
            logger.warning('action_retry: send() not implemented in core module. Integration module should override.')
        return True

    @api.model
    def _refusal_values(self, refusal):
        """What a message shows once the contact gate refused it."""
        return {
            'has_error': True,
            'error_code': refusal.decision.get('code') or False,
            'error_message': refusal.decision.get('user_message') or str(refusal),
        }

    def _record_retry_refusal(self, refusal):
        """Record on this message that the contact gate refused its retry."""
        self.ensure_one()
        logger.info('Retry of message %s refused: %s', self.id, refusal.decision.get('code'))
        self.write(self._refusal_values(refusal))
