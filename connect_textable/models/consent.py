import re

from psycopg2 import IntegrityError

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.addons.phone_validation.tools import phone_validation

from .number import normalize_phone

E164 = re.compile(r'^\+[1-9][0-9]{6,14}$')
_NANP_DIGITS = re.compile(r'^1?([2-9][0-9]{9})$')

# The consent kind that records each message category.
CATEGORY_KINDS = {'transactional': 'informational', 'marketing': 'marketing'}

# What a consent given on a public page records about that page and the visit;
# only the server writes it, and a web form consent needs every field of the
# second tuple.
WEB_FORM_EVIDENCE_FIELDS = (
    'disclosure_ref', 'disclosure_version', 'disclosure_sha256', 'evidence_url',
    'evidence_ip', 'evidence_user_agent', 'campaign_ref')
WEB_FORM_REQUIRED_FIELDS = (
    'disclosure_sha256', 'disclosure_ref', 'evidence_url', 'evidence_ip', 'evidence_user_agent')
# What a revocation or a re-grant links: set by the system, never by a caller.
CONSENT_SYSTEM_FIELDS = ('revoking_message_id', 'optout_id', 'regranted_from_id')


def sanitize_e164(value, company):
    """``value`` in E.164 form when it can be read as a phone number of the
    company's country (NANP when the company has none), else as given
    without formatting."""
    value = normalize_phone(value)
    if not value:
        return value
    country = company.country_id
    formatted = phone_validation.phone_format(
        value, country.code or 'US', country.phone_code or 1,
        force_format='E164', raise_exception=False)
    if formatted and E164.match(formatted):
        return formatted
    nanp = _NANP_DIGITS.match(value)
    return '+1%s' % nanp.group(1) if nanp else value


class ContactConsent(models.Model):
    """Text message consent on the contact consent record.

    A text grant names the phone, the Textable sender number, the kind and
    the evidence. A STOP revokes it; an opt-in after an opt-out is a new row.
    Marketing sends need a standing marketing grant for the recipient on the
    sending number.
    """
    _inherit = 'connect.contact.consent'

    textable_number_id = fields.Many2one(
        'connect.textable.number', string='Sender Number', index=True, ondelete='restrict',
        help='The number the text consent was given to. A STOP sent to this number '
             'withdraws it.')
    disclosure_ref = fields.Char(
        readonly=True, copy=False,
        help='The disclosure text the person saw when they agreed, as model and id.')
    disclosure_version = fields.Integer(
        readonly=True, copy=False, help='The version of that disclosure.')
    disclosure_sha256 = fields.Char(
        string='Disclosure SHA-256', readonly=True, copy=False,
        help='The SHA-256 of the exact disclosure text the person saw.')
    evidence_url = fields.Char(
        string='Page URL', readonly=True, copy=False,
        help='The public page where the person agreed.')
    evidence_ip = fields.Char(
        string='IP Address', readonly=True, copy=False,
        help='The address the agreement came from.')
    evidence_user_agent = fields.Char(
        string='User Agent', readonly=True, copy=False,
        help='The browser that sent the agreement.')
    campaign_ref = fields.Char(
        string='Campaign', readonly=True, copy=False,
        help='The registered texting campaign the page offered, as model and id.')
    revoking_message_id = fields.Many2one(
        'connect.message', string='Revoking Message', readonly=True, ondelete='set null',
        help='The inbound message whose STOP withdrew this consent.')
    optout_id = fields.Many2one(
        'connect.textable.optout', string='Opt-out', readonly=True, ondelete='set null',
        help='The opt-out keyword row of the STOP that withdrew this consent.')
    regranted_from_id = fields.Many2one(
        'connect.contact.consent', string='Re-granted From', readonly=True, ondelete='set null',
        help='The consent a START granted again with this row.')

    _REVOKE_FIELDS = frozenset({
        'revoked_at', 'revoke_source', 'revoking_message_id', 'optout_id'})

    _one_standing_sms_grant = models.UniqueIndex(
        "(phone_e164, textable_number_id, kind) WHERE revoked_at IS NULL AND channel_scope = 'sms'",
        'This number already holds a standing consent of that kind for that phone.',
    )

    @api.constrains('channel_scope', 'textable_number_id', 'phone_e164', 'kind', 'source',
                    'evidence_ref')
    def _check_sms_consent(self):
        for rec in self.filtered(lambda row: row.channel_scope == 'sms'):
            if not rec.textable_number_id:
                raise ValidationError('A text consent names the number it was given to.')
            if not E164.match(rec.phone_e164 or ''):
                raise ValidationError(
                    'A consent needs the phone in E.164 form, for example +12025550147.')
            if rec.kind == 'marketing' and (
                    rec.source == 'manual' or not (rec.evidence_ref or '').strip()):
                raise ValidationError(
                    'A marketing consent needs its source and the evidence of what '
                    'the recipient agreed to.')

    @api.constrains('source', *WEB_FORM_REQUIRED_FIELDS)
    def _check_web_form_evidence(self):
        for rec in self:
            if rec.source != 'web_form' or rec.channel_scope != 'sms':
                continue
            missing = [rec._fields[name].string for name in WEB_FORM_REQUIRED_FIELDS
                       if not (rec[name] or '').strip()]
            if missing:
                raise ValidationError(
                    'A consent from a web form records the page and the wording it was given '
                    'under. Missing: %s.' % ', '.join(missing))

    def _check_sms_recorder(self):
        """Text consents are recorded and withdrawn by Connect administrators;
        the keyword and web form paths run as the system."""
        if not (self.env.su or self.env.user.has_group('connect.group_admin')
                or self.env.is_system()):
            raise AccessError('Only a Connect administrator records text message consent.')

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [dict(vals) for vals in vals_list]
        for vals in vals_list:
            if vals.get('channel_scope', self.env.context.get('default_channel_scope')) != 'sms':
                continue
            self._check_sms_recorder()
            number = self.env['connect.textable.number'].sudo().browse(
                vals.get('textable_number_id'))
            if number:
                vals['company_id'] = number.company_id.id
            if vals.get('phone_e164'):
                vals['phone_e164'] = sanitize_e164(
                    vals['phone_e164'], number.company_id or self.env.company)
            if not self.env.su:
                # A grant arrives standing: a withdrawal is added to it later.
                for name in (*CONSENT_SYSTEM_FIELDS, *WEB_FORM_EVIDENCE_FIELDS):
                    vals.pop(name, None)
        return super().create(vals_list)

    def write(self, vals):
        if any(row.channel_scope == 'sms' for row in self):
            self._check_sms_recorder()
            links = [name for name in ('revoking_message_id', 'optout_id') if name in vals]
            if links and not self.env.su:
                raise AccessError(
                    'The links of a withdrawal are set by the system (%s).' % ', '.join(links))
        return super().write(vals)

    @api.model
    def _grant_web_form(self, number_ids, phone, category, evidence):
        """Record one consent of ``phone`` on each of the numbers, given on
        a public page, with the page's ``evidence``: the disclosure
        (``disclosure_ref``, ``disclosure_version``, ``disclosure_sha256``,
        ``wording``), the visit (``evidence_url``, ``evidence_ip``,
        ``evidence_user_agent``) and the offering ``campaign_ref``. Only
        trusted server code, which runs as the superuser, may call it. A
        number where that phone already holds a standing consent of the
        category keeps it; its row is returned in place of a second one. When
        a concurrent submission records the consent first, that number is
        absent from the rows returned: the other submission wrote it."""
        if not self.env.su:
            raise AccessError('Only the server records a consent given on a web form.')
        if category not in CATEGORY_KINDS:
            raise ValidationError('The consent category %r is not known.' % (category,))
        numbers = self.env['connect.textable.number'].browse(number_ids).exists()
        if not numbers:
            raise ValidationError('A web form consent names the number it was given to.')
        recorded = {name: evidence.get(name) for name in WEB_FORM_EVIDENCE_FIELDS}
        summary = 'Agreed on %s to disclosure %s version %s (SHA-256 %s).' % (
            recorded['evidence_url'], recorded['disclosure_ref'],
            recorded['disclosure_version'], recorded['disclosure_sha256'])
        consents = self.browse()
        for number in numbers:
            standing = self._standing(number, phone, category)
            if not standing:
                try:
                    with self.env.cr.savepoint():
                        standing = self.create(dict(
                            recorded, phone_e164=phone, textable_number_id=number.id,
                            kind=CATEGORY_KINDS[category], channel_scope='sms',
                            source='web_form', evidence_ref=summary,
                            wording=evidence.get('wording') or summary))
                except IntegrityError:
                    standing = self._standing(number, phone, category)
            consents |= standing
        return consents

    @api.model
    def _standing(self, number, phone, category=None):
        """The standing text grants of ``phone`` on ``number``."""
        domain = [('channel_scope', '=', 'sms'), ('textable_number_id', '=', number.id),
                  ('revoked_at', '=', False),
                  ('phone_e164', '=', sanitize_e164(phone, number.company_id))]
        if category:
            domain.append(('kind', '=', CATEGORY_KINDS[category]))
        return self.sudo().search(domain)

    @api.model
    def _revoke_by_keyword(self, number, phone, message, optout=None):
        """A STOP to ``number``: withdraw every standing text consent of
        ``phone`` there, linked to the message and the opt-out row."""
        standing = self._standing(number, phone)
        standing.write({
            'revoked_at': fields.Datetime.now(),
            'revoke_source': 'STOP received in message %s' % message.id,
            'revoking_message_id': message.id,
            'optout_id': optout.id if optout else False,
        })
        return standing

    @api.model
    def _regrant_by_keyword(self, number, phone, message):
        """A START to ``number``: grant again each kind whose latest text
        consent for ``phone`` there a STOP withdrew. Kinds never granted stay
        ungranted."""
        Consent = self.sudo()
        phone = sanitize_e164(phone, number.company_id)
        regranted = Consent.browse()
        for kind in CATEGORY_KINDS.values():
            last = Consent.search([
                ('channel_scope', '=', 'sms'), ('textable_number_id', '=', number.id),
                ('phone_e164', '=', phone), ('kind', '=', kind)], order='id desc', limit=1)
            if not (last.revoked_at and last.revoking_message_id):
                continue
            evidence = ('START received in message %s re-grants the consent withdrawn '
                        'by message %s.' % (message.id, last.revoking_message_id.id))
            regranted |= Consent.create({
                'phone_e164': phone,
                'partner_id': last.partner_id.id,
                'textable_number_id': number.id,
                'kind': kind,
                'channel_scope': 'sms',
                'source': 'sms_reply',
                'evidence_ref': evidence,
                'wording': message.body or evidence,
                'regranted_from_id': last.id,
            })
        return regranted
