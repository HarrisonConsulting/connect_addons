import logging
from datetime import datetime, time, timedelta
from uuid import uuid4

import pytz

from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..tools.textable_client import MAX_MESSAGE_LENGTH, last4
from .consent import sanitize_e164
from .number import projection_allowed
from .message import (
    HELP_KEYWORDS, REQUESTED_BY_CONTEXT_KEY, STOP_KEYWORDS, TextableGateError, _sha256)

_logger = logging.getLogger(__name__)

SEND_CATEGORIES = ('transactional', 'marketing')
# The categories each 10DLC use case of a number covers.
USE_CASE_CATEGORIES = {
    'unset': frozenset({'transactional'}),
    'transactional': frozenset({'transactional'}),
    'marketing': frozenset({'marketing'}),
    'mixed': frozenset({'transactional', 'marketing'}),
}
DEFAULT_SEND_FROM = 8.0
DEFAULT_SEND_UNTIL = 21.0
# A recipient with no known time zone gets marketing only while the window
# is open at both ends of the NANP mainland and island zones.
NANP_EDGE_ZONES = ('America/Puerto_Rico', 'Pacific/Honolulu')
# A keyword reply answers an inbound keyword received at most this long ago.
KEYWORD_REPLY_WINDOW = timedelta(minutes=10)
# The one confirmation of a STOP goes out at most this long after it.
STOP_CONFIRMATION_WINDOW = timedelta(minutes=5)
# Context keys a sender sets: the message category, and the inbound
# keyword message a HELP reply or STOP confirmation answers.
CATEGORY_CONTEXT_KEY = 'connect_sms_category'
KEYWORD_REPLY_CONTEXT_KEY = 'connect_sms_keyword_reply'
# The idempotency key of a keyword reply; only _send_keyword_reply sends under it.
KEYWORD_REPLY_KEY = 'keyword-reply:%s'
# The fields a projected campaign owns on a number's policy; clearing the
# marker or moving the row to another number counts as a change.
PROJECTED_POLICY_FIELDS = (
    'help_reply', 'stop_confirmation', 'projected_campaign_reference', 'number_id')


def _float_time(value):
    hours = int(value)
    minutes = int(round((value - hours) * 60))
    if minutes == 60:
        hours, minutes = hours + 1, 0
    return time(min(hours, 23), minutes)


class SmsPolicy(models.Model):
    """What the Textable send gate consults beyond the number itself.

    A company row holds the marketing send window; a number row holds the
    HELP reply and the STOP confirmation, which are sent only when its
    keyword replies are on. System administrators edit both.
    """
    _name = 'connect.sms.policy'
    _description = 'SMS Compliance Policy'
    _order = 'company_id, number_id'

    name = fields.Char(
        compute='_compute_name',
        help='The company or the number this policy applies to.')
    company_id = fields.Many2one(
        'res.company', required=True, index=True,
        compute='_compute_company_id', store=True, readonly=False, precompute=True,
        help='The company this policy applies to: the number\'s company for a '
             'number\'s policy.')
    number_id = fields.Many2one(
        'connect.textable.number', string='Sender Number', index=True, ondelete='cascade',
        help='Empty for the company\'s policy (quiet hours); set for a number\'s '
             'keyword replies.')
    send_from = fields.Float(
        string='Marketing From', default=DEFAULT_SEND_FROM,
        help='Marketing sends start at this hour, in the recipient\'s time zone '
             '(their contact\'s, otherwise the company\'s). Earlier sends are held until the window opens.')
    send_until = fields.Float(
        string='Marketing Until', default=DEFAULT_SEND_UNTIL,
        help='Marketing sends stop at this hour, in the recipient\'s time zone. '
             'Later sends are held until the next day. Transactional sends are not held.')
    keyword_replies = fields.Boolean(
        string='Send Keyword Replies', default=False,
        help='Answer HELP with the HELP reply and confirm a STOP with the STOP '
             'confirmation. Leave off while the Textable tenant sends its own, '
             'so the recipient does not get two.')
    help_reply = fields.Text(
        string='HELP Reply',
        help='Sent once to a recipient who texts HELP to this number, when '
             'keyword replies are on.')
    stop_confirmation = fields.Text(
        string='STOP Confirmation',
        help='Sent once to a recipient who texts STOP to this number, when '
             'keyword replies are on. It is the last message they receive.')
    projected_campaign_reference = fields.Char(
        string='Projected From Campaign', readonly=True, copy=False,
        help='The registered campaign whose HELP and STOP texts this row carries. '
             'While it is set, edit the texts on the texting campaign: a direct '
             'change is refused.')

    _one_policy_per_company = models.UniqueIndex(
        '(company_id) WHERE number_id IS NULL',
        'This company already has a policy.',
    )
    _one_policy_per_number = models.Constraint(
        'UNIQUE(number_id)',
        'This number already has a policy.',
    )
    _send_window = models.Constraint(
        'CHECK(send_from >= 0 AND send_from < send_until AND send_until <= 24)',
        'The marketing window must start before it ends, within one day.',
    )

    def _check_projection_write(self, vals, rows):
        """Refuse a change to the projected texts of a row that does not
        come from the projection. ``rows`` are the policies written."""
        if projection_allowed(self.env):
            return
        changed = [name for name in PROJECTED_POLICY_FIELDS if name in vals]
        if changed and (rows.filtered('projected_campaign_reference')
                        or vals.get('projected_campaign_reference')):
            raise UserError(
                'The HELP and STOP texts of a projected number are edited on the texting '
                'campaign, and the row stays on its number (%s).' % ', '.join(changed))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._check_projection_write(vals, self.browse())
        return super().create(vals_list)

    def write(self, vals):
        self._check_projection_write(vals, self)
        return super().write(vals)

    def unlink(self):
        if self.filtered('projected_campaign_reference') and not projection_allowed(self.env):
            raise UserError(
                'A projected number keeps the policy that carries its campaign texts.')
        return super().unlink()

    @api.depends('number_id')
    def _compute_company_id(self):
        for rec in self:
            rec.company_id = rec.number_id.company_id or rec.company_id or self.env.company

    @api.depends('company_id', 'number_id')
    def _compute_name(self):
        for rec in self:
            rec.name = rec.number_id.display_name or rec.company_id.display_name

    @api.constrains('company_id', 'number_id', 'help_reply', 'stop_confirmation')
    def _check_number(self):
        for rec in self:
            if rec.number_id and rec.number_id.company_id != rec.company_id:
                raise ValidationError('A number\'s policy belongs to the number\'s company.')
            for text in (rec.help_reply, rec.stop_confirmation):
                if text and len(text) > MAX_MESSAGE_LENGTH:
                    raise ValidationError(
                        'A keyword reply has at most %d characters.' % MAX_MESSAGE_LENGTH)

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    @api.model
    def _company_policy(self, company):
        return self.sudo().search(
            [('company_id', '=', company.id), ('number_id', '=', False)], limit=1)

    @api.model
    def _number_policy(self, number):
        return self.sudo().search([('number_id', '=', number.id)], limit=1)

    @api.model
    def _keyword_kind(self, keyword):
        if keyword in HELP_KEYWORDS:
            return 'help'
        if keyword in STOP_KEYWORDS:
            return 'stop'
        return None

    @api.model
    def _keyword_reply_text(self, number, kind):
        """The text answering a ``kind`` keyword ('help' or 'stop') on
        ``number``, or False while its keyword replies are off."""
        policy = self._number_policy(number)
        if not (policy.keyword_replies and kind):
            return False
        text = policy.help_reply if kind == 'help' else policy.stop_confirmation
        return (text or '').strip() or False

    # ------------------------------------------------------------------
    # What the send gate consults
    # ------------------------------------------------------------------

    @api.model
    def _send_category(self):
        """The category the sender gave in the context; transactional
        when it gave none."""
        category = self.env.context.get(CATEGORY_CONTEXT_KEY) or 'transactional'
        if category not in SEND_CATEGORIES:
            raise TextableGateError(
                'invalid_category', 'the message category %r is not known.' % (category,))
        return category

    @api.model
    def _keyword_reply_to(self, number, recipient, body, user, claim_key):
        """The inbound keyword message this send answers, or an empty
        recordset when it answers none.

        The answer must go to the phone that sent a HELP or STOP to this
        number within the reply window, as the number's configured text for
        that keyword, while its keyword replies are on, under the idempotency
        key only _send_keyword_reply gives it. Verified, it is a
        transactional send.
        """
        Message = self.env['connect.message'].sudo()
        reference = self.env.context.get(KEYWORD_REPLY_CONTEXT_KEY)
        if not reference:
            return Message.browse()
        refused = TextableGateError(
            'keyword_reply_unverified',
            'the reply does not answer a recent HELP or STOP to this number '
            'with its configured text.')
        if not isinstance(reference, int) or isinstance(reference, bool):
            raise refused
        message = Message.browse(reference).exists()
        text = self._keyword_reply_text(number, self._keyword_kind(message.textable_keyword))
        expected_key = message and self.env['connect.message']._textable_send_keys(
            number, recipient, '', None, None, user, KEYWORD_REPLY_KEY % message.id)[0]
        if not (message and text and body == text and claim_key == expected_key
                and message.textable_number_id == number
                and message.textable_state == 'received'
                and sanitize_e164(message.from_number, number.company_id) == recipient
                and message.create_date >= fields.Datetime.now() - KEYWORD_REPLY_WINDOW):
            raise refused
        return message

    @api.model
    def _stop_confirmation_optout(self, number, recipient, reply_to):
        """The opt-out row of the STOP ``reply_to`` (already verified to
        carry the configured text) when its one confirmation may still go
        out: the number's own keyword handling recorded that STOP for this
        phone, it arrived within five minutes, and no confirmation was
        claimed for it. Empty otherwise. Nothing else reaches an opted-out
        phone."""
        Optout = self.env['connect.textable.optout']
        if not reply_to or self._keyword_kind(reply_to.textable_keyword) != 'stop':
            return Optout
        if reply_to.create_date < fields.Datetime.now() - STOP_CONFIRMATION_WINDOW:
            return Optout
        return Optout.sudo().search([
            ('message_id', '=', reply_to.id), ('action', '=', 'stop'),
            ('number_id', '=', number.id), ('phone', '=', recipient),
            ('confirmation_claimed', '=', False)], limit=1)

    @api.model
    def _check_use_case(self, number, category):
        if category not in USE_CASE_CATEGORIES.get(number.campaign_use_case, ()):
            raise TextableGateError(
                'category_outside_use_case',
                'a %s message is outside the 10DLC use case of %s.' % (category, number.name))

    @api.model
    def _check_consent_and_quiet_hours(self, number, recipient, category, now=None):
        """Marketing needs a standing marketing consent for the recipient
        on this number, and is refused with the time quiet hours end
        (``quiet_hours``, ``textable_deferred_until``); the Odoo SMS sender
        keeps such a text queued. Transactional sends pass."""
        if category != 'marketing':
            return
        consent = self.env['connect.contact.consent']._standing(number, recipient, 'marketing')
        if not consent:
            raise TextableGateError(
                'marketing_without_consent',
                'the recipient %s has no standing marketing consent on %s.'
                % (last4(recipient), number.name))
        resume = self._quiet_hours_resume(number, recipient, consent[:1].partner_id, now)
        if resume:
            error = TextableGateError(
                'quiet_hours',
                'marketing to %s is held for the recipient\'s quiet hours until %s UTC.'
                % (last4(recipient), fields.Datetime.to_string(resume)))
            error.textable_deferred_until = resume
            raise error

    @api.model
    def _recipient_zones(self, number, recipient, partner=None):
        partner = partner or self.env['connect.message']._textable_find_partner(
            recipient, number.company_id)
        zone = partner.tz or number.company_id.partner_id.tz
        return (zone,) if zone else NANP_EDGE_ZONES

    @api.model
    def _quiet_hours_resume(self, number, recipient, partner=None, now=None):
        """When marketing to ``recipient`` may go, as a naive UTC datetime,
        or None while the company's send window is open where they are."""
        policy = self._company_policy(number.company_id)
        start = policy.send_from if policy else DEFAULT_SEND_FROM
        until = policy.send_until if policy else DEFAULT_SEND_UNTIL
        utc_now = pytz.utc.localize(now or fields.Datetime.now())
        resume = None
        for name in self._recipient_zones(number, recipient, partner):
            zone = pytz.timezone(name)
            local = utc_now.astimezone(zone)
            hour = local.hour + local.minute / 60 + local.second / 3600
            if start <= hour < until:
                continue
            day = local.date() if hour < start else local.date() + timedelta(days=1)
            opens = zone.localize(datetime.combine(day, _float_time(start)))
            opens = opens.astimezone(pytz.utc).replace(tzinfo=None)
            resume = max(resume or opens, opens)
        return resume

    @api.model
    def _record_refusal(self, number, recipient, body, user, category, error):
        """Write the gate's refusal as a refused send intent once the claim
        cursor (``self.env.cr``) rolls back, through a cursor of its own.

        The intent has a key no send claims, and no sender phone: nothing
        was posted, so no relay echo may match it.
        """
        vals = {
            'send_key': 'refused|%s' % uuid4().hex,
            'state': 'refused',
            'number_id': number.id,
            'company_id': number.company_id.id,
            'to_number': recipient,
            'body_hash': _sha256(body),
            'user_id': user.id,
            'requested_by_id': self.env.context.get(REQUESTED_BY_CONTEXT_KEY) or user.id,
            'category': category,
            'refusal_code': error.textable_code,
            'refusal_reason': error.args[0] if error.args else str(error),
            'deferred_until': getattr(error, 'textable_deferred_until', False),
        }
        registry = self.env.registry

        @self.env.cr.postrollback.add
        def record():
            try:
                with registry.cursor() as cr:
                    api.Environment(cr, SUPERUSER_ID, {})['connect.textable.send'].create(vals)
            except Exception:  # noqa: BLE001 - the refusal itself still reaches the caller
                _logger.exception(
                    'Textable refusal %s to %s was not recorded.',
                    vals['refusal_code'], last4(recipient))

    # ------------------------------------------------------------------
    # Keyword replies
    # ------------------------------------------------------------------

    @api.model
    def _number_actor(self, number):
        """The first assigned user of ``number`` it accepts as its actor."""
        for connect_user in number.sudo().user_ids.sorted('id'):
            actor = connect_user.user
            try:
                number.with_user(actor)._authorize_credentials()
            except AccessError:
                continue
            return actor
        return self.env['res.users']

    @api.model
    def _queue_keyword_reply(self, number, phone, message, kind):
        """After this transaction commits, answer the keyword ``message``
        when ``number`` has keyword replies on and a text for ``kind``."""
        if not self._keyword_reply_text(number, kind):
            return
        registry = self.env.registry
        args = (number.id, phone, message.id, kind)

        @self.env.cr.postcommit.add
        def reply():
            try:
                with registry.cursor() as cr:
                    api.Environment(cr, SUPERUSER_ID, {})[self._name]._send_keyword_reply(*args)
            except Exception:  # noqa: BLE001 - the later post-commit hooks still run
                _logger.exception(
                    'Textable %s reply to %s on number %s failed.', kind, last4(phone), args[0])

    @api.model
    def _send_keyword_reply(self, number_id, phone, message_id, kind):
        """Send the reply to one keyword message through the send path,
        as the number's own user, once per message."""
        number = self.env['connect.textable.number'].sudo().browse(number_id).exists()
        text = number and self._keyword_reply_text(number, kind)
        if not text:
            return self.env['connect.message']
        actor = self._number_actor(number)
        if not actor:
            _logger.warning(
                'Textable %s reply on number %s not sent: no assigned user may send '
                'from it.', kind, number.id)
            return self.env['connect.message']
        recipient = sanitize_e164(phone, number.company_id)
        try:
            with self.env['connect.contact.gate'].with_company(number.company_id)._wrapper_admission(
                    'textable', 'sms', recipient, sender=number.phone_number):
                return self.env['connect.message'].with_user(actor).with_context(
                    **{KEYWORD_REPLY_CONTEXT_KEY: message_id}
                )._textable_send(
                    recipient, text, sender_number=number,
                    idempotency_key=KEYWORD_REPLY_KEY % message_id)
        except UserError as exc:
            _logger.warning(
                'Textable %s reply to %s on number %s not sent: %s',
                kind, last4(phone), number.id, exc)
            return self.env['connect.message']
