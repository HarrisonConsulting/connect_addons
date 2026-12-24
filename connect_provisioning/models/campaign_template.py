from collections import defaultdict

from odoo import fields, models

USE_CASES = [
    ('CUSTOMER_CARE', 'Customer care'), ('ACCOUNT_NOTIFICATION', 'Account notifications'),
    ('DELIVERY_NOTIFICATION', 'Delivery notifications'), ('2FA', 'Two-factor codes'),
    ('MARKETING', 'Marketing'), ('MIXED', 'Mixed'), ('LOW_VOLUME', 'Low volume'),
    ('SECURITY_ALERT', 'Security alerts'), ('POLLING_VOTING', 'Polling and voting'),
    ('CHARITY', 'Charity'), ('POLITICAL', 'Political'), ('EMERGENCY', 'Emergency'),
    ('AGENTS_FRANCHISES', 'Agents and franchises'), ('SWEEPSTAKES', 'Sweepstakes'),
]

PLACEHOLDERS = (
    '{brand} {program} {frequency} {support_phone} {support_email} {website} '
    '{optin_url} {privacy_url} {terms_url}')


class ProvisioningCampaignTemplate(models.Model):
    _name = 'connect.provisioning.campaign.template'
    _description = 'Texting campaign template'
    _order = 'sequence, id'

    _use_case_unique = models.Constraint('UNIQUE (use_case)', 'Each use case has one template.')

    name = fields.Char(required=True, translate=True, help='The card title in the registration wizard.')
    sequence = fields.Integer(default=10, help='The order of the cards in the wizard.')
    use_case = fields.Selection(USE_CASES, required=True, help='The registry use case this template starts.')
    scrutiny_note = fields.Char(
        translate=True, help='What reviewers expect of this use case and how much throughput it gets.')
    frequency_text = fields.Char(
        translate=True, help='The default message frequency sentence, shown in the opt-in confirmation.')
    description_tmpl = fields.Text(
        string='Description', help='The campaign description. Placeholders: ' + PLACEHOLDERS + '.')
    message_flow_tmpl = fields.Text(
        string='Message flow', help='How people opt in. Placeholders: ' + PLACEHOLDERS + '.')
    sample_tmpl_1 = fields.Text(string='Sample 1', help='A sample message. Placeholders: ' + PLACEHOLDERS + '.')
    sample_tmpl_2 = fields.Text(string='Sample 2', help='A sample message. Placeholders: ' + PLACEHOLDERS + '.')
    sample_tmpl_3 = fields.Text(string='Sample 3', help='A sample message. Placeholders: ' + PLACEHOLDERS + '.')
    help_tmpl = fields.Text(string='HELP reply', help='The reply to HELP. Placeholders: ' + PLACEHOLDERS + '.')
    optout_tmpl = fields.Text(string='STOP confirmation', help='The reply to STOP. Placeholders: ' + PLACEHOLDERS + '.')
    optin_tmpl = fields.Text(string='Opt-in confirmation', help='The confirmation after opting in. Placeholders: ' + PLACEHOLDERS + '.')

    def _render(self, values):
        """The campaign values this template gives, with placeholders filled from values."""
        self.ensure_one()
        fill = defaultdict(str, values)

        def render(text):
            return (text or '').format_map(fill)

        return {
            'use_case': self.use_case,
            'sub_use_cases': 'CUSTOMER_CARE,MARKETING' if self.use_case == 'MIXED' else False,
            'description': render(self.description_tmpl),
            'message_flow': render(self.message_flow_tmpl),
            'sample_1': render(self.sample_tmpl_1),
            'sample_2': render(self.sample_tmpl_2),
            'sample_3': render(self.sample_tmpl_3),
            'help_message': render(self.help_tmpl),
            'optout_message': render(self.optout_tmpl),
            'optin_message': render(self.optin_tmpl),
            'frequency_text': render(self.frequency_text),
        }
