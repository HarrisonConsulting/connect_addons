from odoo import _, fields, models
from odoo.exceptions import UserError

from ..models.brand import BRAND_STATES, normalise_phone
from ..models.campaign import CAMPAIGN_STATES


class ProvisioningManualResultWizard(models.TransientModel):
    _name = 'connect.provisioning.manual.result.wizard'
    _description = 'Record a provider portal result'

    request_id = fields.Many2one(
        'connect.provisioning.request', required=True, domain="[('action', '=', 'packet'), ('state', '=', 'waiting')]",
        help='The packet step the provider portal answered.')
    kind = fields.Char(compute='_compute_kind', help='Whether the packet was a registration or a number.')
    brand_registry_id = fields.Char(string='Brand ID', help='The brand ID the portal shows.')
    brand_state = fields.Selection(
        [s for s in BRAND_STATES if s[0] != 'draft'], string='Brand state', help='The brand state the portal shows.')
    campaign_registry_id = fields.Char(string='Campaign ID', help='The campaign ID the portal shows.')
    campaign_state = fields.Selection(
        [s for s in CAMPAIGN_STATES if s[0] != 'draft'], string='Campaign state', help='The campaign state the portal shows.')
    e164 = fields.Char(string='Number', help='The number the provider assigned, for a number packet.')
    note = fields.Text(help='Anything the provider said that the record should keep.')

    def _compute_kind(self):
        for wizard in self:
            wizard.kind = (wizard.request_id.payload_frozen or {}).get('kind') or ''

    def action_record(self):
        self.ensure_one()
        request = self.request_id
        if request.state != 'waiting' or request.action != 'packet':
            raise UserError(_('Only a packet that is waiting for the portal takes a result.'))
        brand_values, campaign_values, e164 = {}, {}, False
        if self.kind == 'number':
            e164 = normalise_phone(self.e164)
            if not e164:
                raise UserError(_('Enter the number the provider assigned, such as +13125550123.'))
        else:
            if not (self.brand_state or self.campaign_state):
                raise UserError(_('Record the brand or the campaign state the portal shows.'))
            if self.brand_state or self.brand_registry_id:
                brand_values = {'registry_detail': self.note or False}
                if self.brand_registry_id:
                    brand_values['registry_brand_id'] = self.brand_registry_id
                if self.brand_state:
                    brand_values['registry_state'] = self.brand_state
            if self.campaign_state or self.campaign_registry_id:
                campaign_values = {'registry_detail': self.note or False}
                if self.campaign_registry_id:
                    campaign_values['registry_campaign_id'] = self.campaign_registry_id
                if self.campaign_state:
                    campaign_values['registry_state'] = self.campaign_state
        request._record_manual_result(brand_values, campaign_values, e164, self.note)
        return {'type': 'ir.actions.act_window_close'}
