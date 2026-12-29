import logging

import psycopg2

from odoo import SUPERUSER_ID, _, models, fields, api
from odoo.exceptions import ValidationError
from odoo.fields import Domain
from odoo.models import Constraint

logger = logging.getLogger(__name__)


class ConnectConversation(models.Model):
    _name = 'connect.conversation'
    _description = 'Message Conversation'
    _order = 'last_message_date DESC'
    _rec_name = 'name'

    name = fields.Char(compute='_compute_name', store=True, help="Display name: partner name or phone number")
    conversation_key = fields.Char(
        string='Conversation Key', compute='_compute_conversation_key',
        store=True, index=True, help="Canonical key for deduplication: channel:phone1|phone2 (sorted)")
    channel_type = fields.Selection([
        ('sms', 'SMS'),
        ('whatsapp', 'WhatsApp'),
    ], required=True, default='sms', help="Communication channel for this conversation")
    phone_a = fields.Char(
        string='Line', required=True, index=True,
        help="Our number: the line this conversation is on")
    provider = fields.Selection(
        selection='_selection_provider', string='Provider', index=True,
        help="The messaging provider that owns the line")
    phone_b = fields.Char(
        string='Their Number', required=True,
        help="The external party phone number")
    partner_id = fields.Many2one(
        'res.partner', string='Contact', ondelete='set null', index=True,
        help="Resolved contact for the external party")
    partner_image = fields.Binary(related='partner_id.image_128')
    message_ids = fields.One2many(
        'connect.message', 'conversation_id', string='Messages', help='Messages in this conversation.')
    last_message_date = fields.Datetime(
        compute='_compute_last_message', store=True,
        help="Date of the most recent message")
    last_message_preview = fields.Text(
        compute='_compute_last_message', store=True, groups='connect.group_admin',
        help="Preview of the most recent message, whichever company it belongs to")
    last_message_company_id = fields.Many2one(
        'res.company', compute='_compute_last_message', store=True, groups='connect.group_admin',
        help="The company whose people may read the most recent message")
    last_message_body = fields.Text(
        compute='_compute_last_message_body', search='_search_last_message_body', compute_sudo=True,
        help="Preview of the most recent message, blank when it belongs to another company")
    company_id = fields.Many2one(
        'res.company', compute='_compute_last_message', store=True, index=True,
        help="The company every message in this conversation belongs to. "
             "Empty when any message belongs to another company or to none.")
    last_message_direction = fields.Selection([
        ('incoming', 'Incoming'),
        ('outgoing', 'Outgoing'),
    ], compute='_compute_last_message', store=True, help='Whether the latest message came in or went out.')
    message_count = fields.Integer(
        compute='_compute_last_message', store=True,
        help="Total number of messages in conversation")
    last_error_message = fields.Char(
        compute='_compute_has_error', store=True,
        help="Why the most recent failed message in this conversation failed")
    has_error = fields.Boolean(
        compute='_compute_has_error', store=True,
        help="Whether any message in this conversation has an error")
    active = fields.Boolean(default=True, help='Clear to archive the conversation.')

    _conversation_key_unique = Constraint(
        'UNIQUE(conversation_key)',
        'A conversation with this phone pair and channel already exists!')

    @api.model
    def _selection_provider(self):
        """Every installed messaging provider, as connect.user offers them."""
        field = self.env['connect.user']._fields['message_provider']
        return list(field._description_selection(self.env) or [])

    @api.depends('partner_id', 'partner_id.name', 'phone_b')
    def _compute_name(self):
        for rec in self:
            if rec.partner_id and rec.partner_id.name:
                rec.name = rec.partner_id.name
            elif rec.phone_b:
                rec.name = rec.phone_b
            else:
                rec.name = 'New Conversation'

    @api.depends('channel_type', 'phone_a', 'phone_b')
    def _compute_conversation_key(self):
        for rec in self:
            phones = sorted([rec.phone_a or '', rec.phone_b or ''])
            rec.conversation_key = f"{rec.channel_type}:{phones[0]}|{phones[1]}"

    @api.depends(
        'message_ids.create_date', 'message_ids.body', 'message_ids.direction',
        'message_ids.media_ids.content_type')
    def _compute_last_message(self):
        for rec in self:
            messages = rec.message_ids.sorted('create_date', reverse=True)
            if messages:
                last = messages[0]
                rec.last_message_date = last.create_date
                rec.last_message_preview = last._preview_text()
                rec.last_message_company_id = last._owner_company()
                rec.last_message_direction = last.direction
            else:
                rec.last_message_date = False
                rec.last_message_preview = False
                rec.last_message_company_id = False
                rec.last_message_direction = False
            rec.message_count = len(rec.message_ids)
            owners = {message._owner_company() for message in rec.message_ids}
            rec.company_id = owners.pop() if len(owners) == 1 else False

    def _sees_every_company(self):
        return self.env.uid == SUPERUSER_ID or self.env.user.has_group('connect.group_admin')

    @api.depends('last_message_preview', 'last_message_company_id')
    @api.depends_context('uid', 'allowed_company_ids')
    def _compute_last_message_body(self):
        everything = self._sees_every_company()
        for rec in self:
            owner = rec.last_message_company_id
            readable = everything or not owner or owner in self.env.companies
            rec.last_message_body = rec.last_message_preview if readable else False

    def _search_last_message_body(self, operator, value):
        domain = Domain('last_message_preview', operator, value)
        if not self._sees_every_company():
            domain &= Domain('last_message_company_id', 'in', [False, *self.env.companies.ids])
        # Both fields are an administrator's to read, so the search on them runs as one.
        return [('id', 'in', self.sudo().with_context(active_test=False)._search(domain))]

    @api.depends('message_ids.has_error', 'message_ids.error_message')
    def _compute_has_error(self):
        for rec in self:
            failed = rec.message_ids.filtered('has_error').sorted(
                lambda m: (m.create_date, m.id), reverse=True)
            rec.has_error = bool(failed)
            rec.last_error_message = failed[:1].error_message or False

    @api.model
    def get_or_create(self, channel_type, phone_a, phone_b, partner=None, provider=None):
        """Find or create a conversation for the given phone pair and channel.

        Returns the conversation record. One that held only another company's
        messages opens to the person starting it; each message keeps its own readers.
        """
        phones = sorted([phone_a or '', phone_b or ''])
        key = f"{channel_type}:{phones[0]}|{phones[1]}"
        conv = self._keyed(key)
        if conv:
            conv._complete(partner, provider)
            return conv
        vals = {
            'channel_type': channel_type,
            'phone_a': phone_a,
            'phone_b': phone_b,
            'partner_id': partner.id if partner else False,
            'provider': provider or False,
        }
        try:
            with self.env.cr.savepoint():
                return self.create(vals)
        except psycopg2.IntegrityError:
            # Another message on the same pair created it first.
            return self._keyed(key)

    @api.model
    def _keyed(self, key):
        found = self.sudo().with_context(active_test=False).search([('conversation_key', '=', key)], limit=1)
        conv = found.with_env(self.env)
        if conv and not conv.has_access('read') and self.has_access('read'):
            found.company_id = False
        return conv

    def _complete(self, partner, provider):
        """Fill in what we know now and did not before, and bring an archived conversation back."""
        self.ensure_one()
        vals = {}
        if partner and not self.partner_id:
            vals['partner_id'] = partner.id
        if provider and not self.provider:
            vals['provider'] = provider
        if not self.active:
            vals['active'] = True
        if vals:
            self.write(vals)

    @api.onchange('partner_id')
    def _onchange_partner_id(self):
        if self.partner_id:
            phone = self.partner_id.phone_sanitized or self.partner_id.mobile or self.partner_id.phone
            if phone:
                self.phone_b = phone

    def send_message(self, body):
        """Send a message in this conversation. Routes to SMS or WhatsApp."""
        self.ensure_one()
        if not body or not body.strip():
            raise ValidationError(_('Message body cannot be empty.'))
        # The contact is the source record, so the text and its reply post
        # to the contact's chatter.
        res_model, res_id = (
            ('res.partner', self.partner_id.id) if self.partner_id
            else (None, None))
        if self.channel_type == 'sms':
            message = self.env['connect.message'].send(
                recipient=self.phone_b,
                body=body,
                outgoing_callerid=self.phone_a,
                res_model=res_model,
                res_id=res_id,
            )
            # A number typed in national form is recorded in international
            # form; the text still shows where it was written.
            if message and message.conversation_id != self:
                message.sudo().conversation_id = self
        elif self.channel_type == 'whatsapp':
            sender = self._whatsapp_sender(self.phone_a)
            if not sender:
                raise ValidationError(_('No WhatsApp sender available for this number.'))
            sender.send_whatsapp(
                recipient=self.phone_b,
                body=body,
                res_model=res_model,
                res_id=res_id,
            )

    @api.model
    def _whatsapp_sender(self, number=None):
        """The WhatsApp sender of our `number`, else the default sender.
        None when no installed provider carries WhatsApp."""
        return None

    def get_messages(self, limit=100, offset=0):
        """Return messages for the chat thread widget, ordered oldest first."""
        self.ensure_one()
        messages = self.env['connect.message'].search_read(
            [('conversation_id', '=', self.id)],
            fields=[
                'body', 'direction', 'create_date', 'sender_user',
                'partner', 'media_widget', 'status', 'status_display',
                'message_type', 'has_error', 'contact_refused', 'error_message', 'from_number', 'to_number',
            ],
            order='create_date ASC',
            limit=limit,
            offset=offset,
        )
        return messages
