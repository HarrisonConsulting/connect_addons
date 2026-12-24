from odoo import api, models


class ContactGate(models.AbstractModel):
    _inherit = 'connect.contact.gate'

    @api.model
    def _sms_origin(self, sms_api):
        """Odoo texts a company sends through Textable are recorded under
        the Textable origin."""
        if getattr(sms_api, '_connect_textable', False):
            return 'textable'
        return super()._sms_origin(sms_api)
