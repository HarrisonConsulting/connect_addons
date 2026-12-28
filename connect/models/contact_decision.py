# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..tools.contact_contract import (
    CATEGORIES, CHANNELS, PATHS, STAGES, get_code, ledger_append, ledger_append_open,
)
from ..tools.cron import wake_cron

_logger = logging.getLogger(__name__)

SEAL_FIELDS = ('chain_seq', 'prev_hash', 'row_hash', 'sealed_at')


class ContactAppendOnly(models.AbstractModel):
    """Evidence rows that are only ever appended.

    ORM writes and deletes raise. A database trigger refuses any change to a
    hashed column, any change to a seal column once the row is sealed, and
    every DELETE, so raw SQL cannot rewrite evidence either.
    """
    _name = 'connect.contact.append_only'
    _description = 'Append-only contact evidence'
    _ledger_hashed_fields = ()

    @api.model_create_multi
    def create(self, vals_list):
        if not ledger_append_open():
            raise UserError('%s rows are appended by the contact gate only.' % self._description)
        return super().create(vals_list)

    def write(self, vals):
        raise UserError('%s rows cannot be changed.' % self._description)

    def unlink(self):
        raise UserError('%s rows cannot be deleted.' % self._description)

    @api.model
    def _append(self, vals_list):
        with ledger_append():
            return self.sudo().create(vals_list)

    def init(self):
        super().init()
        if self._abstract or not self._ledger_hashed_fields:
            return
        table = self._table
        hashed = [self._fields[name].name for name in self._ledger_hashed_fields]
        seal = [name for name in SEAL_FIELDS if name in self._fields]

        def row(prefix, names):
            return 'ROW(%s)' % ', '.join('%s.%s' % (prefix, n) for n in names)

        seal_check = ''
        if seal:
            seal_check = (
                "IF OLD.chain_seq IS NOT NULL AND %s IS DISTINCT FROM %s THEN "
                "RAISE EXCEPTION '%s rows are sealed'; END IF;"
                % (row('OLD', seal), row('NEW', seal), table))
        self.env.cr.execute("""
            CREATE OR REPLACE FUNCTION %(table)s_append_only() RETURNS trigger AS $body$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION '%(table)s rows cannot be deleted';
                END IF;
                IF %(old)s IS DISTINCT FROM %(new)s THEN
                    RAISE EXCEPTION '%(table)s hashed columns cannot change';
                END IF;
                %(seal)s
                RETURN NEW;
            END
            $body$ LANGUAGE plpgsql;
            DROP TRIGGER IF EXISTS %(table)s_append_only ON %(table)s;
            CREATE TRIGGER %(table)s_append_only BEFORE UPDATE OR DELETE ON %(table)s
                FOR EACH ROW EXECUTE FUNCTION %(table)s_append_only();
        """ % {
            'table': table,
            'old': row('OLD', hashed),
            'new': row('NEW', hashed),
            'seal': seal_check,
        })


class ContactDecision(models.Model):
    """One gate decision: what enforcement would do and what happened."""
    _name = 'connect.contact.decision'
    _inherit = 'connect.contact.append_only'
    _description = 'Contact decision'
    _order = 'id desc'
    _log_access = False
    _ledger_hashed_fields = (
        'company_id', 'chain', 'kind', 'path', 'origin_key', 'channel',
        'category', 'category_source', 'subject_commitment', 'sender',
        'actor_uid', 'verdict', 'would_verdict', 'code', 'deny_class',
        'enforced', 'honour_ref', 'detail', 'res_model', 'res_id', 'created_at',
    )

    company_id = fields.Many2one(
        'res.company', required=True, ondelete='restrict', index=True,
        help='Company whose contact this decision is about.')
    chain = fields.Selection(
        [('text', 'Text'), ('voice', 'Voice'), ('admin', 'Administration')],
        required=True, default='text',
        help='Hash chain the row is sealed into.')
    kind = fields.Selection(
        [('decision', 'Contact decision'), ('enforcement_change', 'Enforcement change')],
        required=True, default='decision',
        help='A contact decision, or an admin act on enforcement.')
    path = fields.Selection(
        [(p, p.replace('_', ' ').capitalize()) for p in PATHS], required=True,
        help='Wrapper: a send point decided it. Fallback: a carrier client met '
             'a request no wrapper admitted. Dial guard: a call render decided it.')
    origin_key = fields.Char(help='Provider or caller key, such as twilio or iap.')
    channel = fields.Selection([(c, c) for c in CHANNELS], help='Channel of the contact.')
    category = fields.Selection([(c, c) for c in CATEGORIES], help='Contact category.')
    category_source = fields.Selection(
        [('explicit', 'Explicit'), ('mapped', 'Mapped'), ('default', 'Default')],
        help='Where the category came from. Default means no mapping row matched.')
    subject_commitment = fields.Char(
        index=True, help='Keyed hash of the destination; the number itself is never stored.')
    sender = fields.Char(help='Our own line in E.164, when known.')
    actor_uid = fields.Integer(help='Id of the acting user.')
    verdict = fields.Selection(
        [('allow', 'Allow'), ('deny', 'Deny'), ('defer', 'Defer')], required=True,
        help='What happened.')
    would_verdict = fields.Selection(
        [('allow', 'Allow'), ('deny', 'Deny'), ('defer', 'Defer')], required=True,
        help='What enforcing every class would have done.')
    code = fields.Char(index=True, help='The reason code, empty on a clean allow.')
    deny_class = fields.Selection([(s, s) for s in STAGES], help='Class of the code.')
    enforced = fields.Boolean(help='True when the code\'s class was enforced and decided the verdict.')
    honour_ref = fields.Char(help='Honour-map row that made a revocation enforceable.')
    detail = fields.Json(help='Every finding of every stage, with what it saw.')
    res_model = fields.Char(help='Model of the record the contact was made from.')
    res_id = fields.Integer(help='Id of that record.')
    created_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True, help='When the decision was made.')
    chain_seq = fields.Integer(help='Position in the chain; empty until sealed.')
    prev_hash = fields.Char(help='Hash of the previous sealed row.')
    row_hash = fields.Char(help='Hash of this row and the previous hash.')
    sealed_at = fields.Datetime(help='When the seal cron chained this row.')

    _unsealed_idx = models.Index("(company_id, chain, id) WHERE chain_seq IS NULL")
    _chain_head_idx = models.Index("(company_id, chain, chain_seq) WHERE chain_seq IS NOT NULL")

    @api.model
    def _append(self, vals_list):
        records = super()._append(vals_list)
        wake_cron(self.env, 'connect.cron_contact_seal_ledger')
        return records

    def as_dict(self):
        self.ensure_one()
        code = self.code or ''
        known = get_code(code)
        return {
            'verdict': self.verdict,
            'would_verdict': self.would_verdict,
            'code': code,
            'deny_class': self.deny_class or '',
            'enforced': self.enforced,
            'final': bool(known and known.final),
            'retry_after': None,
            'required_in_call': [],
            'required_in_body': [],
            'basis': None,
            'category': self.category or '',
            'category_source': self.category_source or '',
            'user_message': known.help if known and self.verdict != 'allow' else '',
            'decision_id': self.id,
        }


class ContactExecution(models.Model):
    """A carrier request that went out under a decision."""
    _name = 'connect.contact.execution'
    _inherit = 'connect.contact.append_only'
    _description = 'Contact execution'
    _order = 'id desc'
    _log_access = False
    _ledger_hashed_fields = ('company_id', 'decision_id', 'carrier', 'resource', 'path', 'created_at')

    company_id = fields.Many2one(
        'res.company', required=True, ondelete='restrict', index=True,
        help='Company that made the request.')
    decision_id = fields.Many2one(
        'connect.contact.decision', ondelete='restrict', index=True,
        help='Decision the request went out under.')
    carrier = fields.Char(required=True, help='Carrier client that made the request.')
    resource = fields.Char(help='Carrier resource, such as messages or calls.')
    path = fields.Selection(
        [(p, p.replace('_', ' ').capitalize()) for p in PATHS], required=True,
        help='Fallback means no wrapper admitted the request first.')
    created_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True, help='When the request went out.')
