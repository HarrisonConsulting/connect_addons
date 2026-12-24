from collections import defaultdict

from odoo import api, fields, models


class SmsSms(models.Model):
    _inherit = 'sms.sms'

    connect_category = fields.Selection(
        [('transactional', 'Transactional'), ('marketing', 'Marketing')],
        string='Message Category', copy=False,
        help='Whether the message is an update the recipient expects '
             '(transactional) or a promotion (marketing). Empty when the '
             'sender did not say. The context key connect_sms_category '
             'sets it on messages created under it.')

    @api.model_create_multi
    def create(self, vals_list):
        category = self.env.context.get('connect_sms_category')
        if category:
            for vals in vals_list:
                vals.setdefault('connect_category', category)
        return super().create(vals_list)

    def _split_by_api(self):
        # The provider is a company setting, as in sms_twilio.
        sms_by_company = defaultdict(lambda: self.env['sms.sms'])
        todo_via_super = self.browse()
        for sms in self:
            sms_by_company[sms._get_sms_company()] += sms
        for company, company_sms in sms_by_company.items():
            if company.sms_provider == 'textable':
                sms_api = company._get_sms_api_class()(self.env)
                sms_api._set_company(company)
                yield sms_api, company_sms
            else:
                todo_via_super += company_sms
        if todo_via_super:
            yield from super(SmsSms, todo_via_super)._split_by_api()

    def _get_send_batch_size(self):
        # Each message is one sequential request to Textable.
        companies = self._get_sms_company()
        if companies and any(company.sms_provider == 'textable' for company in companies):
            return int(self.env['ir.config_parameter'].sudo().get_param(
                'connect_textable.sms.session.batch.size', 10))
        return super()._get_send_batch_size()
