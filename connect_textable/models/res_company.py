from odoo import fields, models

from ..tools.sms_api import SmsApiTextable


class ResCompany(models.Model):
    _inherit = 'res.company'

    sms_provider = fields.Selection(
        selection_add=[('textable', 'Send via Connect')],
        ondelete={'textable': 'set default'},
        help='Who sends this company\'s Odoo text messages. "Send via Connect" '
             'sends through the company\'s Textable sender number, behind the '
             'Textable send gate.',
    )

    def _get_sms_api_class(self):
        self.ensure_one()
        if self.sms_provider == 'textable':
            return SmsApiTextable
        return super()._get_sms_api_class()
