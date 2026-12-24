from odoo import fields, models


class ProvisioningFindingAcceptWizard(models.TransientModel):
    _name = 'connect.provisioning.finding.accept.wizard'
    _description = 'Accept a warning'

    finding_id = fields.Many2one(
        'connect.provisioning.finding', required=True, domain="[('severity', '=', 'warn')]",
        help='The warning to accept.')
    rule_code = fields.Char(related='finding_id.rule_code', help='The rule the warning comes from.')
    message = fields.Text(related='finding_id.message', help='What the warning says.')
    reason = fields.Text(required=True, help='Why this warning is acceptable. It is kept on the finding.')

    def action_accept(self):
        self.ensure_one()
        self.finding_id._accept(self.reason)
        return {'type': 'ir.actions.act_window_close'}
