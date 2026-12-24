from odoo import api, models

from ..models.policy import CATEGORY_CONTEXT_KEY


class SendSMS(models.TransientModel):
    _inherit = 'sms.composer'

    def _prepare_mass_sms(self, records, sms_record_values):
        """Texts written to a list of records are marketing unless the caller
        declares another category in the context."""
        if not self.env.context.get(CATEGORY_CONTEXT_KEY):
            self = self.with_context(**{CATEGORY_CONTEXT_KEY: 'marketing'})
        return super()._prepare_mass_sms(records, sms_record_values)

    @api.model
    def _list_all_numbers(self):
        """Textable lines this user can send from, and only while Textable sends."""
        try:
            numbers = list(super()._list_all_numbers())
        except AttributeError:
            numbers = []
        if self.env['connect.settings']._get_message_provider() != 'textable':
            return numbers
        seen = {number for number, _label in numbers if number}
        for line in self._textable_sendable_numbers():
            if line.phone_number not in seen:
                numbers.append((line.phone_number, line.phone_number))
                seen.add(line.phone_number)
        return numbers

    @api.model
    def _default_outgoing_callerid(self):
        """The user's first Textable line when Textable sends, else the other provider's."""
        parent = super()
        fallback = (
            parent._default_outgoing_callerid()
            if hasattr(parent, '_default_outgoing_callerid') else False)
        if self.env['connect.settings']._get_message_provider() != 'textable':
            return fallback
        line = self._textable_sendable_numbers()[:1]
        return line.phone_number or fallback

    @api.model
    def _textable_sendable_numbers(self):
        """Active approved numbers this user can send from, ordered sequence, id.

        Send refuses an archived number, an unapproved campaign, another
        company, and a number this user is not assigned to. A superuser
        environment is the privileged path send already allows, and that
        path skips assignment only.
        """
        Number = self.env['connect.textable.number'].sudo()
        user = self.env.user
        if not user.active or user.share or user._is_public() or not user.company_ids:
            return Number.browse()
        privileged = bool(self.env.su or user._is_superuser())
        domain = [
            ('active', '=', True),
            ('campaign_state', '=', 'approved'),
            ('phone_number', '!=', False),
            ('company_id', 'in', user.company_ids.ids),
        ]
        if not privileged:
            connect_user = self.env['connect.user'].sudo().search(
                [('user', '=', user.id)], limit=1)
            if not connect_user:
                return Number.browse()
            if not user.has_group('base.group_system') and (
                    connect_user.message_provider != 'textable'
                    or not user.has_group('connect.group_user')):
                return Number.browse()
            domain.append(('user_ids', 'in', connect_user.ids))
        return Number.search(domain)
