# -*- coding: utf-8 -*-

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class SendSMS(models.TransientModel):
    _inherit = 'sms.composer'

    outgoing_callerid = fields.Selection(
        selection='_list_all_numbers',
        string='From',
        help='The line this message is sent from.',
    )

    @api.model
    def _sending_provider(self):
        """The provider that sends this person's texts, or False while none is settled.

        The composer opens without one. Sending asks again and says what to select.
        """
        try:
            return self.env['connect.settings']._get_message_provider()
        except UserError:
            return False

    @api.model
    def _list_all_numbers(self):
        """Lines the provider that will send this message can use.

        A messaging module extends this and adds its own lines only while
        it is that provider.
        """
        return []

    @api.model
    def _default_outgoing_callerid(self):
        """The user's line on the provider that will send, or False."""
        return False

    @api.model
    def _allowed_outgoing_callerids(self):
        return {number for number, _label in self._list_all_numbers() if number}

    def _outgoing_callerid_to_send(self):
        """A From value the active provider can send from, or False."""
        self.ensure_one()
        allowed = self._allowed_outgoing_callerids()
        if self.outgoing_callerid in allowed:
            return self.outgoing_callerid
        fallback = self._default_outgoing_callerid()
        if fallback in allowed:
            return fallback
        return False

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        if 'outgoing_callerid' not in fields_list:
            return values
        allowed = self._allowed_outgoing_callerids()
        chosen = values.get('outgoing_callerid')
        if chosen not in allowed:
            fallback = self._default_outgoing_callerid()
            values['outgoing_callerid'] = fallback if fallback in allowed else False
        return values

    def _recipient_to_send(self):
        """The one number this text goes to, read as typed for the record's contact."""
        self.ensure_one()
        if self.composition_mode == 'numbers':
            # The web phone edits numbers, not the document recipient widget.
            typed = self.numbers
        elif self.comment_single_recipient:
            # The editable destination wins, an explicit clear included.
            typed = self.recipient_single_number_itf
        else:
            typed = ','
        if typed and ',' in typed:
            raise ValidationError(_('Choose one recipient for a text message.'))
        contact, country = self.env['res.partner'], None
        if self.res_model and self.res_id:
            record = self.env[self.res_model].browse(self.res_id).exists()
            if record:
                contact = record._mail_get_partners()[record.id][:1]
                country = record._phone_get_country().get(record.id)
        return self.env['connect.user'].text_recipient(
            typed, contact, self._outgoing_callerid_to_send(), country)

    def _action_send_sms(self):
        self.env['connect.message'].send(
            self._recipient_to_send(), self.body, self.res_id, self.res_model,
            self._outgoing_callerid_to_send())
