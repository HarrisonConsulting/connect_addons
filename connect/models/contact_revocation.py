# -*- coding: utf-8 -*-
import hashlib
import logging
import re
import unicodedata
import uuid

from odoo import api, fields, models

from ..tools.concurrency import reraise_if_concurrency_retry
from ..tools.contact_contract import CHANNELS, COMMITMENT_KEY_PARAM, commitment, normalize_destination

_logger = logging.getLogger(__name__)

# Whole-message keywords. A provider's own words are matched exactly; nothing
# buried in a longer message counts as a keyword.
REVOKE_WORDS = frozenset({'stop', 'stopall', 'unsubscribe', 'cancel', 'end', 'quit', 'optout', 'revoke'})
RESTORE_WORDS = frozenset({'start', 'unstop', 'yes'})
# A restore under the wider reach rules: YES is a reply, not an opt-in.
REACH_RESTORE_WORDS = frozenset({'start', 'unstop'})
HELP_WORDS = frozenset({'help', 'info'})

NATURAL_REVOKE = (
    'please stop', 'stop texting', 'stop calling', 'stop messaging', 'stop contacting',
    'stop sending', 'no more calls', 'no more texts', 'no more messages',
    'take me off', 'remove me', 'delete my number', "don't contact", 'do not contact',
    "don't text", 'do not text', "don't call", 'do not call', 'leave me alone',
    'unsubscribe me', 'opt me out', 'opt out', 'i revoke', 'i withdraw',
)
WRONG_NUMBER = (
    'wrong number', 'not my number', 'wrong person', 'you have the wrong',
    "isn't the right number", 'no longer my number', 'number has changed',
)


def _fold(text):
    """Lower case, no accents, punctuation or repeated whitespace."""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace('’', "'")
    text = re.sub(r"[^\w\s']", ' ', text, flags=re.UNICODE).replace('_', ' ')
    return re.sub(r'\s+', ' ', text).strip()


def classify(text):
    """``(classifier, keyword)`` for an inbound text.

    ``keyword`` is the folded message when the whole message is a revoke,
    restore or help word, and '' otherwise.
    """
    folded = _fold(text)
    if not folded:
        return 'other', ''
    squashed = folded.replace(' ', '')
    if squashed in REVOKE_WORDS:
        return 'revoke', squashed
    if squashed in RESTORE_WORDS:
        return 'restore', squashed
    if squashed in HELP_WORDS:
        return 'help', squashed
    if any(p in folded for p in WRONG_NUMBER):
        return 'wrong_number', ''
    if any(p in folded for p in NATURAL_REVOKE):
        return 'revoke', ''
    words = folded.split()
    if any(w in REVOKE_WORDS for w in words) or 'dont' in words or "don't" in words:
        return 'ambiguous', ''
    return 'other', ''


class ContactRevocation(models.Model):
    """An inbound revocation, restore or hold, as intake recorded it."""
    _name = 'connect.contact.revocation'
    _inherit = 'connect.contact.append_only'
    _description = 'Contact revocation'
    _order = 'received_at desc, id desc'
    _log_access = False
    _ledger_hashed_fields = (
        'company_id', 'source', 'external_id', 'subject_commitment', 'line_e164',
        'channel', 'kind', 'classifier', 'keyword', 'dnc_marketing', 'text_sha256',
        'received_at',
    )

    company_id = fields.Many2one(
        'res.company', required=True, ondelete='restrict', index=True,
        help='Company whose line received the message.')
    source = fields.Char(required=True, help='Intake that recorded the row, such as twilio.')
    external_id = fields.Char(required=True, help='Provider id of the inbound message.')
    subject_commitment = fields.Char(
        required=True, index=True, help='Keyed hash of the sender; the number itself is never stored.')
    line_e164 = fields.Char(index=True, help='Our own line the message reached, in E.164.')
    channel = fields.Selection([(c, c) for c in CHANNELS], required=True, help='Channel the message arrived on.')
    kind = fields.Selection([
        ('keyword', 'Keyword'),
        ('natural', 'Natural language'),
        ('dtmf_optout', 'Key-press opt-out'),
        ('manual', 'Recorded by a person'),
        ('import', 'Imported'),
        ('do_not_call', 'Do not call'),
    ], required=True, help='Keyword: the whole message is a provider keyword. Do not call: '
                           'the person asked never to be called, such as by an opt-out on a call.')
    classifier = fields.Selection([
        ('revoke', 'Revoke'),
        ('restore', 'Restore'),
        ('help', 'Help'),
        ('wrong_number', 'Wrong number'),
        ('ambiguous', 'Ambiguous'),
        ('other', 'Other'),
    ], required=True, help='What the message asks for.')
    keyword = fields.Char(help='The keyword, folded, when the message is one.')
    dnc_marketing = fields.Boolean(help='The recipient asked for no marketing; never cleared by a restore.')
    text_sha256 = fields.Char(help='SHA-256 of the message text; the text itself is not kept here.')
    received_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True, help='When the message arrived.')

    _source_uniq = models.UniqueIndex('(source, external_id)', 'An inbound message is recorded once.')

    @api.model
    def _commitment_key(self):
        return self.env['ir.config_parameter'].sudo().get_param(COMMITMENT_KEY_PARAM) or ''

    @api.model
    def _record_intake(self, company, source, external_id, sender, line_e164, channel, text):
        """Record an inbound message that revokes, restores or holds contact.

        Runs in a savepoint and raises only a concurrent write, which replays
        the inbound request, so intake cannot break the handler. Returns the row, or an empty recordset.
        """
        classifier, keyword = classify(text)
        if classifier in ('other', 'help'):
            return self.browse()
        key = self._commitment_key()
        if not key:
            _logger.error('Contact revocation from %s not recorded: the commitment key is missing.', source)
            return self.browse()
        if not sender or not external_id:
            return self.browse()
        try:
            with self.env.cr.savepoint():
                existing = self.sudo().search(
                    [('source', '=', source), ('external_id', '=', external_id)], limit=1)
                if existing:
                    return existing
                return self._append([{
                    'company_id': company.id,
                    'source': source,
                    'external_id': external_id,
                    'subject_commitment': commitment(key, sender),
                    'line_e164': line_e164 or False,
                    'channel': channel,
                    'kind': 'keyword' if keyword else 'natural',
                    'classifier': classifier,
                    'keyword': keyword or False,
                    'dnc_marketing': classifier == 'revoke',
                    'text_sha256': hashlib.sha256((text or '').encode()).hexdigest(),
                }])
        except Exception as error:
            reraise_if_concurrency_retry(error)
            _logger.exception('Contact revocation from %s could not be recorded.', source)
            return self.browse()

    @api.model
    def _record_do_not_call(self, company, number, source, channel='ai_voice'):
        """Put ``number`` on the company's do-not-call list at once.

        Returns the row. Raises when the number or the commitment key is
        missing, so an opt-out is never silently lost.
        """
        e164 = normalize_destination(number or '')
        key = self._commitment_key()
        if not e164 or not key:
            raise ValueError('A do-not-call entry needs a dialable number and the commitment key.')
        return self._append([{
            'company_id': company.id,
            'source': source,
            'external_id': uuid.uuid4().hex,
            'subject_commitment': commitment(key, e164),
            'channel': channel,
            'kind': 'do_not_call',
            'classifier': 'revoke',
            'dnc_marketing': True,
        }])

    @api.model
    def _reach_holds(self, subject):
        """Rows that hold contact under the wider reach rules.

        A revoke, wrong number or ambiguous row holds until a later START or
        UNSTOP on the same line. YES restores nothing here.
        """
        rows = self.sudo().search([('subject_commitment', '=', subject)], order='received_at, id')
        held = {}
        for row in rows:
            line = row.line_e164 or ''
            if row.classifier in ('revoke', 'wrong_number', 'ambiguous'):
                held[line] = row
            elif row.classifier == 'restore' and row.keyword in REACH_RESTORE_WORDS:
                held.pop(line, None)
        return self.browse([r.id for r in held.values()])
