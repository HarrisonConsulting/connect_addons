"""Document-scoped access to Twilio files and safe conversation matching."""

from datetime import timedelta

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.addons.connect.compat import invalidate_read_access
from odoo.exceptions import AccessError, MissingError, UserError, ValidationError
from odoo.fields import Domain

from .message_media import STATES
from .twilio_api import require_admin
from .whatsapp import is_bsuid, is_phone

ADMIN = 'connect.group_admin'


class MessageAccess(models.Model):
    _inherit = 'connect.message'

    twilio_media_ids = fields.One2many('connect.twilio.message.media', 'message_id', groups=ADMIN, copy=False)
    twilio_files = fields.Html('Attachments', compute='_compute_twilio_files', compute_sudo=False)
    twilio_company_id = fields.Many2one('res.company', readonly=True, copy=False, index=True, ondelete='restrict')
    twilio_unmatched = fields.Boolean(
        'Waiting for an administrator', readonly=True, copy=False,
        help='Connect could not tell whose text this is. Only Connect administrators see it until it is filed on a record.')
    twilio_received_at = fields.Datetime('Received by Twilio', readonly=True, copy=False)

    @api.depends('status', 'account_sid')
    def _compute_status_display(self):
        super()._compute_status_display()
        icons = {'scheduled': 'clock-o', 'accepted': 'clock-o', 'undelivered': 'times-circle',
                 'canceled': 'ban', 'unconfirmed': 'question-circle'}
        for msg in self:
            if msg.account_sid and msg.status in icons:
                msg.status_display = '<span class="fa fa-%s" title="%s"/>' % (icons[msg.status], msg.status)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        # Check the final values, including defaults supplied through RPC context.
        if not self.env.su and not self.env.user.has_group(ADMIN) and any(
                rec.account_sid or rec.twilio_message_region or rec.messaging_service_sid
                or rec.twilio_company_id or rec.twilio_unmatched or rec.twilio_opt_out_type
                or rec.twilio_validity_period or rec.twilio_smart_encoding or rec.twilio_as_mms
                or rec.twilio_discard_body or rec.twilio_obfuscate_phone
                or rec.twilio_attempt or rec.twilio_sent_at or rec.twilio_num_segments or rec.twilio_reported_price
                or rec.twilio_sender_policy or rec.twilio_actual_sender or rec.twilio_service_name
                or rec.twilio_shorten_urls or rec.twilio_link_previewed or rec.twilio_link_clicked
                or rec.twilio_verified_arrival or rec.twilio_typing_at or rec.twilio_wa_registration
                or rec.twilio_delivery_channel or rec.twilio_rcs_fallback or rec.twilio_rcs_route
                or rec.twilio_rcs_senders or rec.twilio_rcs_observed or rec.twilio_rcs_media or rec.twilio_rcs_content
                or rec.twilio_rcs_alternatives or rec.twilio_button_text or rec.twilio_button_type
                or rec.twilio_button_payload or rec.twilio_has_location or rec.twilio_location_data
                for rec in records.sudo()):
            raise AccessError('Twilio receipts can only be created by the provider.')
        return records

    def write(self, vals):
        if not self.env.su and not self.env.user.has_group(ADMIN):
            if (any(k.startswith('twilio_') or k in ('account_sid', 'messaging_service_sid') for k in vals)
                    or any(rec.account_sid or rec.messaging_service_sid for rec in self.sudo())):
                raise AccessError('Twilio receipts can only be changed through their message actions.')
        result = super().write(vals)
        if {'twilio_company_id', 'twilio_unmatched', 'sender_user'} & vals.keys():
            invalidate_read_access(self.env, self._name, 'connect.message.media')
        if {'twilio_company_id', 'twilio_unmatched'} & vals.keys():
            self._access_changed()
        return result

    @api.model
    def _held_domain(self):
        return super()._held_domain() | Domain('twilio_unmatched', '=', True)

    def _owner_company(self):
        return self.sudo().twilio_company_id or super()._owner_company()

    def unlink(self):
        # A SQL cascade alone would leave the attachment payload in the filestore.
        self.check_access('unlink')
        self.sudo().twilio_media_ids.unlink()
        return super().unlink()

    def _twilio_can_read_files(self):
        self.ensure_one()
        try:
            self.check_access('read')
            if not self.account_sid or self.twilio_unmatched and not self.env.user.has_group(ADMIN):
                return False
            if self.twilio_company_id and self.twilio_company_id not in self.env.companies:
                return False
            if self.res_model or self.res_id:
                if not self.res_model or self.res_model not in self.env or not self.res_id:
                    return False
                target = self.env[self.res_model].browse(self.res_id).exists()
                if not target or not target.has_access('read'):
                    return False
                if 'company_id' in target and target.company_id and target.company_id not in self.env.companies:
                    return False
            return True
        except (AccessError, MissingError):
            return False

    def _twilio_files(self):
        self.ensure_one()
        # Twilio may transcode or reorder outgoing media. Do not equate the
        # reviewed upload to a particular remote SID by its position alone.
        rows = self.sudo().twilio_media_ids
        return rows.filtered('upload') or rows

    @api.depends_context('uid', 'company')
    @api.depends('account_sid', 'num_media', 'res_model', 'res_id', 'twilio_company_id', 'twilio_unmatched',
                 'twilio_media_ids.state', 'twilio_media_ids.removed')
    def _compute_twilio_files(self):
        status = dict(STATES)
        for msg in self:
            parts = []
            if msg.id and msg.num_media and msg._twilio_can_read_files():
                for item in msg._twilio_files():
                    label = item.filename
                    if item.state == 'ready':
                        label = Markup('<a href="/twilio/media/file/%s/%s">%s</a>') % (msg.id, item.id, label)
                    parts.append(Markup('<li>%s — %s%s</li>') % (
                        label, status[item.state], ' (removed from Twilio)' if item.removed and item.state == 'ready' else ''))
            msg.twilio_files = Markup('<ul>%s</ul>') % Markup('').join(parts) if parts else False

    @api.model
    def _twilio_document(self, model, res_id):
        """Never pass an unchecked caller-provided record into a sudo chatter post."""
        if not res_id and not model:
            return False
        if not res_id or model not in self.env or type(res_id) is not int or res_id <= 0:
            raise ValidationError('Open a valid document before sending.')
        target = self.env[model].browse(res_id).exists()
        if not target:
            raise ValidationError('The linked document no longer exists.')
        # Texting a record needs sight of it: an employee who may read a contact may text them.
        target.check_access('read')
        if 'company_id' in target and target.company_id and target.company_id not in self.env.companies:
            raise AccessError('Use a document in an active company.')
        return target

    @api.model
    def _twilio_identity_scope(self, values, trusted):
        sender = values['from_number']
        ids = {values['twilio_external_user_id'], values['twilio_parent_external_user_id']} - {False}
        if (not is_phone(values['to_number']) or any(not is_bsuid(value) for value in ids)
                or not is_phone(sender) and (not is_bsuid(sender) or ids and sender not in ids)):
            return set(), []
        if not trusted:
            return {sender}, []
        if is_bsuid(sender):
            ids.add(sender)
        if not ids:
            return {sender}, []
        history = [
            ('account_sid', '=', values['account_sid']), ('message_type', '=', 'WhatsApp'),
            ('twilio_message_region', 'in', [False, 'us1']),
            ('direction', '=', 'incoming'), ('to_number', '=', values['to_number']),
            ('twilio_identity_verified', '=', True),
            ('twilio_wa_registration', '=', values['twilio_wa_registration']),
            '|', '|', ('twilio_external_user_id', 'in', sorted(ids)),
            ('twilio_parent_external_user_id', 'in', sorted(ids)), ('from_number', 'in', sorted(ids)),
        ]
        # Bound the distinct address set, not the number of messages. Never
        # traverse another account, business sender or a chain of aliases.
        aliases = self._read_group(history, ['from_number', 'twilio_external_user_id',
                                             'twilio_parent_external_user_id'], ['__count'], limit=10)
        if len(aliases) == 10:
            return set(), []
        addresses = ids | {sender}
        for source, external, parent, _count in aliases:
            addresses.update(filter(None, (source, external, parent)))
        if len({a for a in addresses if is_phone(a)}) > 1:
            return set(), []
        values['twilio_identity_verified'] = True
        return addresses, history + [('res_id', '!=', False), ('twilio_unmatched', '=', False)]

    def action_twilio_file(self):
        """Choose the record a received text belongs to."""
        self.ensure_one()
        require_admin(self)
        return {'type': 'ir.actions.act_window', 'name': _('File on a record'), 'view_mode': 'form', 'target': 'new',
                'res_model': 'connect.twilio.message.filing', 'context': {'default_message_id': self.id}}

    def _twilio_file(self, target):
        """File a received text on a record: its company, contact and readers follow from there."""
        self.ensure_one()
        require_admin(self)
        message = self.sudo()
        if not message.account_sid or message.direction != 'incoming' or message.res_id:
            raise UserError(_('Choose a received text that is not on a record yet.'))
        target.ensure_one()
        target.check_access('write')
        company = target.sudo().company_id if 'company_id' in target else self.env['res.company']
        if company and company not in self.env.companies:
            raise AccessError(_('Use a document in an active company.'))
        number = message.from_number if is_phone(message.from_number) else False
        message.write({
            'res_model': target._name, 'res_id': target.id, 'twilio_unmatched': False,
            'partner': message._message_partner(number, target._name, target.id).id,
            'twilio_company_id': (company or message.twilio_company_id or self.env.company).id})
        message._twilio_post()

    def _twilio_tell_held(self):
        """Tell the company's Connect administrators that a text waits, once a day for each sender.

        A company without one has nobody to file it, so its system administrators hear that instead.
        """
        self.ensure_one()
        if self.search_count([
                ('twilio_unmatched', '=', True), ('from_number', '=', self.from_number), ('id', '!=', self.id),
                ('twilio_company_id', '=', self.twilio_company_id.id),
                ('create_date', '>', fields.Datetime.now() - timedelta(days=1))], limit=1):
            return

        def people(group):
            return self.env.ref(group).all_user_ids.filtered('active')

        def of_company(users):
            return users.filtered(lambda user: self.twilio_company_id in user.company_ids)

        admins, advice = of_company(people(ADMIN)), ''
        if not admins:
            system = people('base.group_system')
            admins = of_company(system) or system
            advice = _('No Connect administrator works in %s. Give someone there that role to see and file it.',
                       self.twilio_company_id.name)
        if admins:
            link = Markup('<a href="/web#id=%s&amp;model=connect.message&amp;view_type=form">%s</a>') % (
                self.id, _('Open the text'))
            # Precedent: /mnt/19/odoo/addons/mail/models/mail_thread.py message_notify
            self.env['mail.thread'].message_notify(
                partner_ids=admins.partner_id.ids, subject=_('A text is waiting to be filed'),
                body=Markup('<p>%s %s %s</p>') % (
                    _('Connect received a text and could not tell which record it belongs to. '
                      'Only administrators see it until it is filed.'), advice, link))

    @api.model
    def _twilio_owner(self, model, res_id):
        """The record a text was sent from, if it still exists, and the company it belongs to."""
        target = self.env[model].sudo().browse(res_id).exists() if model in self.env and res_id else False
        return target, target.company_id if target and 'company_id' in target else self.env['res.company']

    @api.model
    def _twilio_conversation(self, values, domain, quoted, opaque, history=None, routed=False):
        """File a text on the message it quotes, else on the record we last wrote to this address from.

        Texts of several companies, or a hidden address with several records, settle nothing.
        """
        messages = self.sudo()
        previous = messages.search(domain + [('message_sid', '=', quoted)], limit=2) if quoted else messages
        if len(previous) == 1:
            values['parent_message'] = previous.id
        else:
            groups = ['twilio_company_id', 'res_model', 'res_id']
            sent = messages._read_group(domain, groups)
            if opaque:
                sent += messages._read_group(history or [(0, '=', 1)], groups)
                if len({(model, res_id) for _company, model, res_id in sent if res_id}) > 1:
                    return False
            if len({(messages._twilio_owner(model, res_id)[1] or company).id
                    for company, model, res_id in sent} - {False}) > 1:
                return False
            previous = messages.search(domain, order='id desc', limit=1)
            if not previous and history:
                previous = messages.search(history, order='id desc', limit=1)
        target, company = messages._twilio_owner(previous.res_model, previous.res_id)
        if company and previous.twilio_company_id and company != previous.twilio_company_id:
            return False
        company = company or previous.twilio_company_id
        if routed and company and company != self.env.company:
            return False
        if target:
            partner = previous.partner or messages._message_partner(
                False if opaque else values['from_number'], target._name, target.id)
            values.update(res_model=target._name, res_id=target.id, partner=partner.id,
                          twilio_company_id=(company or self.env.company).id)
            return True
        if company:
            values['twilio_company_id'] = company.id
        if opaque:
            return True
        partners = self.env['res.partner'].sudo()
        holders = partners._search_partners_by_number(values['from_number'])
        partner = partners.get_partner_by_number(values['from_number'])
        # One contact shared by every company says nothing about whose text this is. Several do not agree on it.
        owners = {holder.company_id for holder in holders if partner or holder.company_id}
        if partner:
            owners.discard(self.env['res.company'])
        elif any(not holder.company_id for holder in holders):
            owners.add(company or self.env.company)
        if len(owners) > 1:
            return False
        for owner in owners:
            if owner != (company or self.env.company) and (company or routed):
                return False
            # Without a messaging service or an earlier text only the contact says whose text this is.
            values['twilio_company_id'] = owner.id
        values['partner'] = partner.id
        return True
