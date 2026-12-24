# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools.contact_contract import CONSENT_KINDS, normalize_destination

# The revocation classifiers that end a consent granted before them.
REVOKING_CLASSIFIERS = ('revoke', 'wrong_number')


class ContactConsent(models.Model):
    """One grant of consent to AI voice calls or text messages, for one number.

    A row is never deleted. A revoked row stays revoked; consent given again
    is a new row.
    """
    _name = 'connect.contact.consent'
    _description = 'Contact consent'
    _order = 'granted_at desc, id desc'
    _rec_name = 'phone_e164'

    partner_id = fields.Many2one(
        'res.partner', index=True, ondelete='restrict',
        help='The person who gave consent. An AI call consent always names one; a text '
             'consent may know only the number.')
    phone_e164 = fields.Char(
        string='Number', required=True, index=True,
        help='The number the consent covers, in international format.')
    company_id = fields.Many2one(
        'res.company', required=True, index=True, default=lambda self: self.env.company,
        help='The company the person allowed to call them.')
    kind = fields.Selection(
        [('informational', 'Informational'), ('marketing', 'Marketing')],
        required=True, default='informational',
        help='Informational covers calls that sell nothing. Marketing is written consent '
             'to sales calls and covers informational calls too.')
    channel_scope = fields.Selection(
        [('ai_voice', 'AI and artificial-voice calls'), ('sms', 'Text messages')],
        required=True, default='ai_voice',
        help='The kind of contact the consent allows.')
    state = fields.Selection(
        [('granted', 'Granted'), ('revoked', 'Revoked')],
        compute='_compute_state', store=True, index=True,
        help='Granted until the consent is withdrawn.')
    granted_at = fields.Datetime(
        required=True, default=fields.Datetime.now,
        help='When the person gave consent.')
    source = fields.Selection([
        ('web_form', 'Web form'),
        ('keypress', 'Key press on a call'),
        ('recorded_voice', 'Recorded voice'),
        ('sms_reply', 'Text reply'),
        ('contract', 'Contract'),
        ('import', 'Imported'),
        ('manual', 'Recorded by a person'),
    ], required=True, default='manual', help='How the person gave consent.')
    wording = fields.Text(
        required=True,
        help='The exact words the person agreed to, as they read or heard them.')
    evidence_ref = fields.Char(
        string='Evidence',
        help='Where the proof is kept: a form submission, recording, message or document link.')
    evidence_attachment_id = fields.Many2one(
        'ir.attachment', string='Evidence file', ondelete='restrict',
        help='A copy of the proof, such as the signed form or the recording.')
    revoked_at = fields.Datetime(
        readonly=True, help='When the person withdrew consent.')
    revoke_source = fields.Char(
        string='Withdrawn by', readonly=True,
        help='How the person withdrew consent, such as a call opt-out or a request to staff.')

    # Fields set once, by a revocation.
    _REVOKE_FIELDS = frozenset({'revoked_at', 'revoke_source'})

    @api.depends('revoked_at')
    def _compute_state(self):
        for row in self:
            row.state = 'revoked' if row.revoked_at else 'granted'

    @api.constrains('partner_id', 'channel_scope')
    def _check_partner(self):
        for row in self:
            if row.channel_scope == 'ai_voice' and not row.partner_id:
                raise ValidationError(_('Consent to AI calls names the person who gave it.'))

    @api.constrains('wording')
    def _check_wording(self):
        for row in self:
            if not (row.wording or '').strip():
                raise ValidationError(_('Consent needs the exact words the person agreed to.'))

    @api.constrains('granted_at')
    def _check_granted_at(self):
        now = fields.Datetime.now()
        for row in self:
            if row.granted_at and row.granted_at > now:
                raise ValidationError(_('Consent cannot be dated after the moment it is recorded.'))

    @api.constrains('phone_e164')
    def _check_phone(self):
        for row in self:
            if not row.phone_e164 or not row.phone_e164.startswith('+'):
                raise ValidationError(_('Consent needs a dialable number.'))

    @api.model
    def _normalized(self, vals):
        if vals.get('phone_e164'):
            vals['phone_e164'] = normalize_destination(vals['phone_e164']) or vals['phone_e164']
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('revoked_at') or vals.get('revoke_source'):
                raise UserError(_('Record consent as granted; withdraw it afterwards.'))
            self._normalized(vals)
        return super().create(vals_list)

    def write(self, vals):
        changed = set(vals) - {'state'}
        if changed - self._REVOKE_FIELDS:
            raise UserError(_('Consent records cannot be changed. Withdraw this one and record a new one.'))
        if any(row.revoked_at for row in self):
            raise UserError(_('This consent was already withdrawn.'))
        return super().write(vals)

    def unlink(self):
        raise UserError(_('Consent records are kept. Withdraw the consent instead.'))

    def _revoke(self, source):
        granted = self.filtered(lambda row: row.state == 'granted')
        if granted:
            granted.sudo().write({'revoked_at': fields.Datetime.now(), 'revoke_source': source})
        return True

    def action_revoke(self):
        self.check_access('write')
        return self._revoke(_('Withdrawn by %s', self.env.user.name))

    # ------------------------------------------------------------------
    # The gate's read
    # ------------------------------------------------------------------

    @api.model
    def _kind_fits(self, kind, category):
        if category == 'marketing':
            return kind == 'marketing'
        return kind in CONSENT_KINDS

    @api.model
    def _ai_call_consent(self, company_id, partner_id, e164, category, subject):
        """``(consent, code)`` for one AI call. ``code`` is '' when the
        consent admits the call, and the refusal code otherwise."""
        empty = self.browse()
        if not partner_id or not e164:
            return empty, 'consent_missing'
        rows = self.sudo().search([
            ('company_id', '=', company_id),
            ('partner_id', '=', partner_id),
            ('phone_e164', '=', e164),
            ('channel_scope', '=', 'ai_voice'),
        ])
        if not rows:
            return empty, 'consent_missing'
        granted = rows.filtered(lambda row: row.state == 'granted')
        if not granted:
            return empty, 'consent_revoked'
        fitting = granted.filtered(lambda row: self._kind_fits(row.kind, category))
        if not fitting:
            return empty, 'consent_kind'
        consent = fitting[0]
        if self._revoked_since(company_id, subject, e164, consent.granted_at):
            return empty, 'consent_revoked'
        return consent, ''

    @api.model
    def _revoked_since(self, company_id, subject, e164, granted_at):
        """An opt-out, a do-not-call entry or a blacklisting after ``granted_at``.

        A blacklist entry counts from its last write, so an entry reactivated
        after the grant ends it too."""
        if not subject:
            return True
        if self.env['connect.contact.revocation'].sudo().search_count([
            ('company_id', '=', company_id),
            ('subject_commitment', '=', subject),
            ('classifier', 'in', REVOKING_CLASSIFIERS),
            ('received_at', '>=', granted_at),
        ], limit=1):
            return True
        if 'phone.blacklist' in self.env:
            return bool(self.env['phone.blacklist'].sudo().search_count([
                ('number', '=', e164), ('active', '=', True), ('write_date', '>=', granted_at),
            ], limit=1))
        return False
