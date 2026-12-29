# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class ConversationWizard(models.TransientModel):
    _name = 'connect.conversation_wizard'
    _description = 'New Conversation'

    partner_id = fields.Many2one('res.partner', string='Contact',
        help='Contact to start the conversation with.')
    phone = fields.Char(string='Phone Number', help='Number to send the first message to.')
    channel_type = fields.Selection([
        ('sms', 'SMS'),
        ('whatsapp', 'WhatsApp'),
    ], required=True, default='sms', help='Whether the conversation runs over SMS or WhatsApp.')
    phone_a = fields.Char(string='Our Number', compute='_compute_phone_a',
        help='Our number the conversation is sent from.')

    @api.model
    def _sender_number(self, channel):
        if channel == 'sms':
            return self.env['sms.composer']._default_outgoing_callerid()
        if channel == 'whatsapp':
            sender = self.env['connect.conversation']._whatsapp_sender()
            return sender.number if sender else False
        return False

    @api.depends('channel_type')
    @api.depends_context('uid', 'connect_tool_id', 'connect_campaign_id')
    def _compute_phone_a(self):
        for wizard in self:
            try:
                wizard.phone_a = self._sender_number(wizard.channel_type)
            except UserError:
                # Keep the other channel available. Submit reports the setup error.
                wizard.phone_a = False

    @api.onchange('partner_id')
    def _onchange_partner_id(self):
        if self.partner_id:
            phone = (
                self.partner_id.phone_sanitized
                or self.partner_id.mobile
                or self.partner_id.phone
            )
            if phone:
                self.phone = phone

    def action_start_conversation(self):
        """Find or create conversation and open it."""
        self.ensure_one()
        if not self.phone:
            raise ValidationError(_('Phone number is required.'))
        # Resolve again on submit. The read-only preview may be stale.
        number = self._sender_number(self.channel_type)
        if not number:
            raise ValidationError(_('No outgoing number configured. Check your Connect user settings.'))

        conv = self.env['connect.conversation'].get_or_create(
            channel_type=self.channel_type,
            phone_a=number,
            phone_b=self.env['connect.user'].normalize_dial_number(self.phone, self.partner_id.id),
            partner=self.partner_id or None,
            provider=(
                self.env['connect.settings']._get_message_provider()
                if self.channel_type == 'sms'
                else self.env['connect.message'].sudo()._own_lines().get(number)
            ),
        )
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'connect.conversation',
            'res_id': conv.id,
            'view_mode': 'form',
            'target': 'current',
        }
