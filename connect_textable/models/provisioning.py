from odoo import Command, api, models
from odoo.exceptions import UserError, ValidationError

from .consent import sanitize_e164
from .number import CAMPAIGN_PROJECTION_CONTEXT_KEY, CAMPAIGN_USE_CASES

PROJECTED_USE_CASES = tuple(key for key, _label in CAMPAIGN_USE_CASES if key != 'unset')
CAMPAIGN_STATES = ('approved', 'not_approved')
PENDING_REFERENCE = 'pending registration'
PROVISIONING_MANAGER = 'connect_provisioning.group_provisioning_manager'


def _result(ok=True, detail='', error_code=None, data=None):
    """The carrier result dict the provisioning requests read; every step
    here is local and final."""
    return {
        'ok': ok, 'state': 'done' if ok else 'failed', 'carrier_ref': None,
        'carrier_status': None, 'price': None, 'currency': None,
        'price_stated_by': 'unknown', 'detail': detail, 'data': data or {},
        'error_code': error_code, 'retryable': False, 'final': True,
    }


class TextableProvisioning(models.AbstractModel):
    """The provider of record's side of provisioning.

    Textable has no ordering or registration API: a person asks the provider
    of record for a number and records what comes back. This adapter lands
    that number, links people to it, and projects the registered campaign
    onto the number and its HELP and STOP texts. Only system administrators,
    provisioning managers and trusted server code (superuser) reach it;
    everyone else is refused without a write.
    """
    _name = 'connect.textable.provisioning'
    _description = 'Textable Provisioning Adapter'

    @api.model
    def capabilities(self, company_id):
        return {
            'search': False, 'preview': False, 'order': False, 'release': False,
            'brand': False, 'campaign': False, 'attach': False, 'status': False,
            'extension': False, 'manual': True, 'idempotent_actions': [],
            'ready': True, 'not_ready_reason': None,
            'notes': 'The provider of record registers brands and campaigns and issues '
                     'numbers in its own portal. Hand it the packet, then record the result here.',
        }

    @api.model
    def _refusal(self):
        """A refusal result unless the caller is trusted server code, a system
        administrator or a provisioning manager (looked up by external id, so
        no module is imported), else None."""
        if self.env.su or self.env.is_system() or self.env.user.has_group(PROVISIONING_MANAGER):
            return None
        return _result(
            False, 'Only the system and provisioning managers may change a texting number.', error_code='not_authorised')

    @api.model
    def _number(self, company_id, e164):
        """The sender number of ``company_id`` with that phone, or an empty
        recordset."""
        Number = self.env['connect.textable.number'].sudo()
        company = self.env['res.company'].sudo().browse(company_id).exists()
        if not (company and e164):
            return Number.browse()
        return Number.search([
            ('company_id', '=', company.id),
            ('phone_number', '=', sanitize_e164(e164, company))], limit=1)

    @api.model
    def _unknown_number(self, e164):
        return _result(
            False, 'The texting number %s is not set up yet. Record the number the '
                   'provider of record issued.' % (e164 or 'named in this step'),
            error_code='number_not_found')

    @api.model
    def land(self, company_id, e164, before=None):
        """Find the sender number the operator recorded for ``e164``. The
        operator names the number, so ``before`` is not read."""
        refusal = self._refusal()
        if refusal:
            return refusal
        number = self._number(company_id, e164)
        if not number:
            return self._unknown_number(e164)
        return _result(
            detail='Texting number %s is set up.' % number.phone_number,
            data={'res_model': number._name, 'res_id': number.id, 'e164': number.phone_number})

    @api.model
    def assign(self, company_id, e164, line_kind='direct', user_id=False, agent=False,
               extension=False, agent_id=False):
        """Let the Connect user behind ``user_id`` (a res.users id) send from
        the number."""
        refusal = self._refusal()
        if refusal:
            return refusal
        if agent:
            return _result(
                False, 'An AI agent does not send texts. Give it a voice line instead.',
                error_code='agent_unsupported')
        if line_kind == 'extension':
            return _result(
                False, 'A texting number has no extension.', error_code='extension_unsupported')
        number = self._number(company_id, e164)
        if not number:
            return self._unknown_number(e164)
        connect_user = self.env['connect.user'].sudo().search([('user', '=', user_id)], limit=1)
        if not connect_user:
            return _result(
                False, 'Add this person to Connect first.', error_code='connect_user_missing')
        number.write({'user_ids': [Command.link(connect_user.id)]})
        detail = '%s may send texts from %s.' % (connect_user.name, number.phone_number)
        if connect_user.message_provider != 'textable':
            detail += ' Set their message provider to Textable so their texts go through it.'
        return _result(
            detail=detail, data={'res_model': number._name, 'res_id': number.id})

    @api.model
    def unassign(self, company_id, e164):
        """Take every user off the number."""
        refusal = self._refusal()
        if refusal:
            return refusal
        number = self._number(company_id, e164)
        if not number:
            return self._unknown_number(e164)
        number.write({'user_ids': [Command.clear()]})
        return _result(
            detail='No one is assigned to %s now.' % number.phone_number,
            data={'res_model': number._name, 'res_id': number.id})

    @api.model
    def project_campaign(self, company_id, e164, values):
        """Copy a registered campaign onto the number and its policy: the
        campaign state, reference and use case, and the HELP and STOP texts.
        This is the only writer of those fields on a projected number."""
        refusal = self._refusal()
        if refusal:
            return refusal
        number = self._number(company_id, e164)
        if not number:
            return self._unknown_number(e164)
        state = values.get('campaign_state')
        use_case = values.get('campaign_use_case') or number.campaign_use_case
        if state not in CAMPAIGN_STATES or use_case not in PROJECTED_USE_CASES:
            return _result(
                False, 'The campaign state or use case is not one this number can take.',
                error_code='invalid_projection')
        reference = (values.get('campaign_reference') or '').strip()
        projection = {CAMPAIGN_PROJECTION_CONTEXT_KEY: True}
        try:
            with self.env.cr.savepoint():
                number.with_context(**projection).write({
                    'campaign_state': state,
                    'campaign_reference': reference or False,
                    'campaign_use_case': use_case,
                    'campaign_projected': True,
                })
                Policy = self.env['connect.sms.policy'].sudo()
                policy = Policy._number_policy(number) or Policy.create({'number_id': number.id})
                policy.with_context(**projection).write({
                    'help_reply': (values.get('help_reply') or '').strip() or False,
                    'stop_confirmation': (values.get('stop_confirmation') or '').strip() or False,
                    'projected_campaign_reference': reference or PENDING_REFERENCE,
                })
        except (ValidationError, UserError) as exc:
            return _result(
                False, exc.args[0] if exc.args else str(exc), error_code='invalid_projection')
        if state == 'approved':
            detail = 'Texting from %s follows campaign %s.' % (number.phone_number, reference)
        else:
            detail = 'Texting from %s is held until its campaign is approved.' % number.phone_number
        return _result(
            detail=detail,
            data={'res_model': number._name, 'res_id': number.id, 'policy_id': policy.id})
