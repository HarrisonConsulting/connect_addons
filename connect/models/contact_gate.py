# -*- coding: utf-8 -*-
import contextlib
import functools
import hashlib
import logging
import os
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config

from ..tools.contact_contract import (
    ADMISSION_KEY_PARAM, AI_STAGES, CATEGORIES, COMMITMENT_KEY_PARAM, DEFAULT_CATEGORY, KILL_SWITCH_PARAM,
    NEUTRALIZED_PARAM, STAGES, ContactRefused, ContactRequest, Hit,
    bound_cursor, bounded_stage, canonical_json, category_scope, commitment,
    get_code, honour_rows, normalize_destination, open_admission,
    saved_lock_timeout, unregistered_code_raises,
)
from ..tools.cron import wake_cron
from .contact_category_map import METHOD_CATEGORIES

_logger = logging.getLogger(__name__)

VOICE_CHANNELS = ('call', 'ai_voice')
# Stages with work at this stage of the rollout. The others have no source to
# read yet and decide nothing. The AI stages run for ``ai_voice`` only.
ACTIVE_STAGES = (
    'safety', 'fcc_revocation', 'revocation_reach', 'coverage', 'category',
    'consent', 'schedule', 'agent', 'content',
)
UNSEALED_ALERT_MINUTES = 10


class LedgerIntegrity(Exception):
    """A key the stage needs is missing."""


class ContactGate(models.AbstractModel):
    """Decides every outbound contact that reaches it, and records the decision."""
    _name = 'connect.contact.gate'
    _description = 'Contact gate'

    # ------------------------------------------------------------------
    # Install state
    # ------------------------------------------------------------------

    @api.model
    def _ensure_install_state(self, companies=None):
        """Create missing enforcement rows and ledger keys. Idempotent."""
        companies = companies if companies is not None else self.env['res.company'].sudo().search([])
        self.env['connect.contact.enforcement']._ensure_rows(companies)
        icp = self.env['ir.config_parameter'].sudo()
        if not icp.get_param(COMMITMENT_KEY_PARAM):
            icp.set_param(COMMITMENT_KEY_PARAM, secrets.token_hex(32))
        if not self._admission_key_provided() and not icp.get_param(ADMISSION_KEY_PARAM):
            icp.set_param(ADMISSION_KEY_PARAM, secrets.token_hex(32))
        return True

    @api.model
    def _admission_key_provided(self):
        return bool(config.get('connect_contact_admission_key') or os.environ.get('CONNECT_CONTACT_ADMISSION_KEY'))

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    @api.model
    def _request(self, origin_key, channel, to, path, res_model=None, res_id=None,
                 category=None, sender='', company=None, detail=(), faults=()):
        """The request for one contact. A read that fails is noted in its
        ``faults`` and the default stands in for what it would have read."""
        faults = list(faults)
        company_id = company.id if company else self._guard(
            'company', faults, lambda: self.env.company.id, default=0)
        category, source = self._guard(
            'category', faults, self.env['connect.contact.category_map'].sudo()._resolve,
            res_model, category, default=(DEFAULT_CATEGORY, 'default'))
        return ContactRequest(
            company_id=company_id,
            origin_key=origin_key or '',
            channel=channel,
            to=to or '',
            e164=normalize_destination(to or ''),
            path=path,
            category=category,
            category_source=source,
            sender=normalize_destination(sender or '') if sender else '',
            actor_uid=self.env.uid,
            res_model=res_model or '',
            res_id=res_id or 0,
            detail=tuple(detail),
            faults=tuple(faults),
        )

    # ------------------------------------------------------------------
    # Faults
    # ------------------------------------------------------------------

    @api.model
    def _guard(self, where, faults, read, *args, default=None):
        """``read(*args)`` in a savepoint.

        A fault rolls back to the savepoint, so the caller's transaction stays
        usable; it is logged, noted in ``faults`` and gives ``default``.
        """
        try:
            with self.env.cr.savepoint():
                return read(*args)
        except AssertionError:
            raise
        except Exception as error:
            self._note_fault(where, error, faults)
            return default

    @api.model
    def _note_fault(self, where, error, faults):
        _logger.error('Contact gate read %s failed (%s): %s', where, type(error).__name__, error)
        faults.append((where, type(error).__name__))

    @api.model
    def _fault_hit(self, request, where, error):
        """The ``gate_error`` for a fault in a read made before the stages."""
        return self._gate_error(request, False, {'stage': where, 'error': error})

    @api.model
    def _gate_error(self, request, deny_class, detail):
        """A fault of the gate itself. It refuses an AI call and is recorded
        and admitted on every other channel: a human call or text still goes
        out when the gate cannot decide it."""
        ai = request.channel == 'ai_voice'
        return {
            'code': 'gate_error', 'deny_class': deny_class or ('consent' if ai else False),
            'verdict': get_code('gate_error').verdict, 'enforced': ai, 'detail': detail,
        }

    @api.model
    def _gated_client_origins(self):
        return self.env['connect.contact.egress']._gated_client_origins()

    @contextlib.contextmanager
    def _wrapper_admission(self, origin_key, channel, to, res_model=None, res_id=None, sender='',
                           faults=()):
        """Admit one contact at its send point.

        A provider whose carrier client is gated decides there, with the exact
        channel and sender, so the wrapper only opens the admission for it.
        Every other provider is decided here.
        """
        faults = list(faults)
        gated = self._guard('gated_origins', faults, self._gated_client_origins, default=())
        request = self._request(origin_key, channel, to, 'wrapper', res_model, res_id,
                                sender=sender, faults=faults)
        if origin_key and origin_key in gated:
            with open_admission(request):
                yield None
            return
        decision = self._decide(request, raising=True)
        yield decision

    # ------------------------------------------------------------------
    # Decide
    # ------------------------------------------------------------------

    @api.model
    def _decide(self, request, raising=False, coverage_hits=()):
        """Decide ``request`` and record the decision.

        Every read runs in a savepoint, so a fault leaves the caller's
        transaction usable and becomes a ``gate_error`` hit of the stage it
        happened in or feeds. A ``gate_error`` refuses an AI call and is
        recorded and admitted on every other channel; a hit a stage finds,
        such as the kill switch or an opt-out, is enforced by its class.
        ``fcc_revocation`` runs only where the path honours a revocation;
        elsewhere it has nothing to read.

        With ``raising``, an enforced refusal is written on its own committed
        cursor and raised as ``ContactRefused``. Otherwise the decision is
        written on the caller's cursor and returned.
        """
        cr = self.env.cr
        faults = list(request.faults)
        key = self._guard('commitment_key', faults, self._commitment_key, default='')
        saved = self._guard('lock_timeout', faults, saved_lock_timeout, cr)
        subject = commitment(key, request.e164) if key and request.e164 else ''
        found = [self._fault_hit(request, where, error) for where, error in faults]
        for stage in ACTIVE_STAGES:
            if stage == 'fcc_revocation' and not honour_rows(request.origin_key, request.channel):
                continue
            ai_stage = stage in AI_STAGES
            if ai_stage and request.channel != 'ai_voice':
                continue
            state = 'enforce' if ai_stage else self._default_state(stage)
            state_faults = []
            try:
                with bounded_stage(cr, saved):
                    if not ai_stage:
                        state = self._stage_state(request.company_id, stage, state_faults)
                    hits = self._run_stage(stage, request, subject, key, coverage_hits)
            except AssertionError:
                raise
            except Exception as error:
                _logger.error(
                    'Contact gate stage %s failed for %s %s on %s (%s): %s',
                    stage, request.origin_key, request.channel, request.path,
                    type(error).__name__, error)
                hits = [Hit('gate_error', (('stage', stage), ('error', type(error).__name__)))]
            hits = [Hit('gate_error', (('stage', stage), ('read', where), ('error', kind)))
                    for where, kind in state_faults] + list(hits)
            for hit in hits:
                found.append(self._classify_hit(stage, hit, request, state))
        return self._conclude(request, subject, found, raising)

    @api.model
    def _commitment_key(self):
        return self.env['ir.config_parameter'].sudo().get_param(COMMITMENT_KEY_PARAM) or ''

    @api.model
    def _state(self, company_id, deny_class):
        return self.env['connect.contact.enforcement'].sudo()._state(company_id, deny_class)

    @api.model
    def _default_state(self, deny_class):
        return self.env['connect.contact.enforcement']._default_state(deny_class)

    @api.model
    def _stage_state(self, company_id, deny_class, faults):
        """The class's enforcement state. A read that fails is noted in
        ``faults`` and gives the class's default."""
        state = self._guard('state', faults, self._state, company_id, deny_class)
        return state or self._default_state(deny_class)

    @api.model
    def _classify_hit(self, stage, hit, request, state):
        code = get_code(hit.code)
        detail = dict(hit.detail)
        deny_class = stage
        name = hit.code
        if code is None:
            if unregistered_code_raises():
                raise AssertionError('Unregistered contact code %s from stage %s' % (hit.code, stage))
            detail.update(stage=stage, unregistered_code=hit.code)
            name = 'gate_error'
        elif code.deny_class:
            deny_class = code.deny_class
        if name == 'gate_error':
            return self._gate_error(request, deny_class, detail)
        if deny_class != stage:
            faults = []
            state = self._stage_state(request.company_id, deny_class, faults)
            if faults:
                detail.update(state_error=faults[0][1])
                if request.channel == 'ai_voice':
                    return self._gate_error(request, deny_class, detail)
        return {
            'code': name, 'deny_class': deny_class, 'verdict': code.verdict,
            'enforced': state == 'enforce', 'detail': detail,
        }

    @api.model
    def _run_stage(self, stage, request, subject, key, coverage_hits):
        return getattr(self, '_stage_%s' % stage)(request, subject, key, coverage_hits)

    @api.model
    def _stage_safety(self, request, subject, key, coverage_hits):
        icp = self.env['ir.config_parameter'].sudo()
        hits = []
        if icp.get_param(KILL_SWITCH_PARAM):
            hits.append(Hit('kill_switch'))
        if icp.get_param(NEUTRALIZED_PARAM) and self._neutralized_refuses():
            hits.append(Hit('database_neutralized'))
        return hits

    @api.model
    def _neutralized_refuses(self):
        """A neutralized copy refuses contact, except while its test suite runs:
        the suite's sends are fakes and its databases are neutralized clones."""
        return not config['test_enable']

    @api.model
    def _stage_fcc_revocation(self, request, subject, key, coverage_hits):
        rows = honour_rows(request.origin_key, request.channel)
        if not rows:
            return []
        hits = []
        for row in rows:
            if row.source == 'contact_revocation' and not key:
                raise LedgerIntegrity('commitment key missing')
            seen = row.reader(self.env, request, subject)
            if seen:
                hits.append(Hit('recipient_opted_out', tuple(
                    {'honour_ref': row.ref, 'source': row.source, 'scope': row.scope, **seen}.items())))
        return hits

    @api.model
    def _stage_revocation_reach(self, request, subject, key, coverage_hits):
        hits = []
        if request.e164 and 'phone.blacklist' in self.env:
            listed = self.env['phone.blacklist'].sudo()._search(
                [('number', '=', request.e164), ('active', '=', True)], limit=1)
            if list(listed):
                hits.append(Hit('revocation_reach', (
                    ('source', 'phone_blacklist'), ('scope', 'all'),
                    ('why', 'the blacklist is not honoured on this path'))))
        if not request.e164:
            return hits
        if not key:
            raise LedgerIntegrity('commitment key missing')
        honoured = set()
        for row in honour_rows(request.origin_key, request.channel):
            seen = row.reader(self.env, request, subject)
            if seen and seen.get('revocation_id'):
                honoured.add(seen['revocation_id'])
        for row in self.env['connect.contact.revocation']._reach_holds(subject):
            if row.id in honoured:
                continue
            hits.append(Hit('revocation_reach', (
                ('source', row.source), ('scope', 'all'), ('revocation_id', row.id),
                ('classifier', row.classifier), ('channel', row.channel),
                ('why', 'no honour-map row covers this line and channel'))))
        return hits

    @api.model
    def _stage_coverage(self, request, subject, key, coverage_hits):
        hits = list(coverage_hits)
        if request.path == 'wrapper' and request.origin_key not in self._gated_client_origins():
            hits.append(Hit('no_gate_for_provider', (('origin', request.origin_key),)))
        return hits

    @api.model
    def _stage_category(self, request, subject, key, coverage_hits):
        if request.category not in CATEGORIES:
            return [Hit('invalid_category', (('category', request.category),))]
        return []

    @api.model
    def _stage_consent(self, request, subject, key, coverage_hits):
        detail = request.detail_dict()
        partner_id = detail.get('partner_id') or 0
        _consent, code = self.env['connect.contact.consent']._ai_call_consent(
            request.company_id, partner_id, request.e164, request.category, subject)
        if code:
            return [Hit(code, (('partner_id', partner_id), ('category', request.category)))]
        return []

    @api.model
    def _stage_schedule(self, request, subject, key, coverage_hits):
        company = self.env['res.company'].sudo().browse(request.company_id)
        partner = self.env['res.partner'].sudo().browse(request.detail_dict().get('partner_id') or [])
        zones = self._callee_time_zones(partner, request.e164)
        if not zones:
            return [Hit('schedule_tz_unknown')]
        now = self._now()
        outside = [zone for zone in zones if not company._connect_ai_window_holds(now, zone)]
        if outside:
            return [Hit('schedule_window', (('zones', ','.join(outside)),))]
        return []

    @api.model
    def _stage_agent(self, request, subject, key, coverage_hits):
        if request.detail_dict().get('dial') == 'provider':
            return [Hit('agent_provider_dial')]
        return []

    @api.model
    def _now(self):
        return fields.Datetime.now()

    @api.model
    def _callee_time_zones(self, partner, e164):
        """The callee's zones: the partner's own, else every zone the number
        maps to. Empty when neither is known; the company's zone is never a
        stand-in for the callee's."""
        if partner and partner.tz and _known_zone(partner.tz):
            return [partner.tz]
        return [zone for zone in self._number_time_zones(e164) if _known_zone(zone)]

    @api.model
    def _number_time_zones(self, e164):
        if not e164 or not e164.startswith('+'):
            return []
        try:
            import phonenumbers
            from phonenumbers import timezone as number_timezone
        except ImportError:
            _logger.warning('phonenumbers has no time zone data here; AI calls need the partner time zone.')
            return []
        try:
            number = phonenumbers.parse(e164, None)
        except phonenumbers.NumberParseException:
            return []
        return list(number_timezone.time_zones_for_number(number))

    # ------------------------------------------------------------------
    # AI voice calls
    # ------------------------------------------------------------------

    @api.model
    def _ai_call_request(self, to, partner=None, res_model=None, res_id=None, category=None,
                         company=None, origin_key='ai_voice', dial='ours', moment='dial'):
        return self._request(
            origin_key, 'ai_voice', to, 'dial_guard', res_model, res_id, category=category,
            company=company, detail=(
                ('partner_id', partner.id if partner else 0), ('dial', dial), ('moment', moment)))

    @api.model
    def _admit_ai_call(self, to, partner=None, res_model=None, res_id=None, category=None,
                       company=None, origin_key='ai_voice', dial='ours', moment='dial',
                       raising=True):
        """Decide one AI voice call before it is dialed or joined.

        Returns the decision shape. An allowed call also carries
        ``consent_id``, ``disclosure`` (the text to play first) and
        ``request``, to open as the admission around the dial. A refusal is
        recorded, noted in the chatter of the partner and of the record the
        call came from, and raised as ``ContactRefused`` when ``raising``.
        """
        request = self._ai_call_request(
            to, partner, res_model, res_id, category, company, origin_key, dial, moment)
        try:
            decision = self._decide(request, raising=raising)
        except ContactRefused as refused:
            self._note_ai_refusal(refused.decision, partner, res_model, res_id, to, separate=True)
            raise
        if decision['verdict'] != 'allow':
            self._note_ai_refusal(decision, partner, res_model, res_id, to, separate=False)
            return decision
        company = self.env['res.company'].sudo().browse(request.company_id)
        consent, _code = self.env['connect.contact.consent']._ai_call_consent(
            request.company_id, partner.id if partner else 0, request.e164, request.category,
            commitment(self._commitment_key(), request.e164))
        return dict(decision, consent_id=consent.id, request=request,
                    disclosure=company._connect_ai_disclosure())

    @contextlib.contextmanager
    def _ai_call_admission(self, to, **kwargs):
        """``_admit_ai_call``, with the admission open for the carrier client
        below it while the call is dialed. Yields the decision."""
        decision = self._admit_ai_call(to, **kwargs)
        if decision['verdict'] != 'allow':
            yield decision
            return
        with open_admission(decision['request']):
            yield decision

    @api.model
    def _note_ai_refusal(self, decision, partner, res_model, res_id, to, separate):
        """A chatter note on the partner and the originating record. Never raises."""
        body = Markup('%s<br/>%s') % (
            _('AI call to %(number)s not placed (%(code)s).', number=to or '?', code=decision.get('code') or ''),
            escape(decision.get('user_message') or ''))

        def post(env):
            targets = []
            if partner:
                targets.append(env['res.partner'].browse(partner.id))
            if res_model and res_id and res_model in env and not (
                    partner and res_model == 'res.partner' and res_id == partner.id):
                record = env[res_model].browse(res_id).exists()
                if record and hasattr(record, 'message_post'):
                    targets.append(record)
            for target in targets:
                target.sudo().message_post(body=body, message_type='comment', subtype_xmlid='mail.mt_note')

        try:
            if separate:
                with self.env.registry.cursor() as cr:
                    post(api.Environment(cr, self.env.uid, dict(self.env.context)))
            else:
                with self.env.cr.savepoint():
                    post(self.env)
        except Exception:
            _logger.error('AI call refusal note for decision %s could not be posted.',
                          decision.get('decision_id'), exc_info=True)

    @api.model
    def _stage_content(self, request, subject, key, coverage_hits):
        if not request.e164:
            return [Hit('destination_invalid', (('to_kind', 'empty' if not request.to else 'unparsed'),))]
        return []

    # ------------------------------------------------------------------
    # Conclude and record
    # ------------------------------------------------------------------

    @api.model
    def _conclude(self, request, subject, found, raising):
        enforced = [hit for hit in found if hit['enforced']]
        first = enforced[0] if enforced else (found[0] if found else None)
        would = found[0]['verdict'] if found else 'allow'
        verdict = enforced[0]['verdict'] if enforced else 'allow'
        honour_ref = next((h['detail'].get('honour_ref') for h in found if h['detail'].get('honour_ref')), '')
        vals = {
            'company_id': request.company_id,
            'chain': 'voice' if request.channel in VOICE_CHANNELS else 'text',
            'kind': 'decision',
            'path': request.path,
            'origin_key': request.origin_key,
            'channel': request.channel,
            'category': request.category if request.category in CATEGORIES else False,
            'category_source': request.category_source,
            'subject_commitment': subject or False,
            'sender': request.sender or False,
            'actor_uid': request.actor_uid,
            'verdict': verdict,
            'would_verdict': would,
            'code': first['code'] if first else False,
            'deny_class': first['deny_class'] if first else False,
            'enforced': bool(enforced),
            'honour_ref': honour_ref or False,
            'detail': {'hits': found, **request.detail_dict()},
            'res_model': request.res_model or False,
            'res_id': request.res_id,
            'created_at': fields.Datetime.now(),
        }
        refused = verdict != 'allow'
        decision_id = self._write_decision(vals, separate=refused and raising)
        if not decision_id and not refused and request.channel == 'ai_voice':
            # An AI call goes out only on a recorded decision.
            unrecorded = self._gate_error(request, 'consent', {'stage': 'ledger', 'error': 'unrecorded'})
            vals.update(verdict=unrecorded['verdict'], code='gate_error', deny_class='consent', enforced=True)
            verdict = vals['verdict']
            enforced = [unrecorded]
            refused = True
        code = get_code(vals['code']) if vals['code'] else None
        shape = {
            'verdict': verdict,
            'would_verdict': would,
            'code': vals['code'] or '',
            'deny_class': vals['deny_class'] or '',
            'enforced': bool(enforced),
            'final': bool(code and code.final),
            'retry_after': None,
            'required_in_call': [],
            'required_in_body': [],
            'basis': None,
            'category': request.category,
            'category_source': request.category_source,
            'user_message': code.help if code and refused else '',
            'decision_id': decision_id,
        }
        if refused and raising:
            raise ContactRefused(shape)
        return shape

    @api.model
    def _write_decision(self, vals, separate=False):
        """Append the decision. Returns its id, or 0 when the write failed.

        A refusal stands whether or not it is written; ``_conclude`` refuses
        an allowed AI call whose decision could not be written.
        """
        try:
            if separate:
                with self.env.registry.cursor() as cr:
                    bound_cursor(cr)
                    env = api.Environment(cr, self.env.uid, {})
                    return env['connect.contact.decision']._append([vals]).id
            with self.env.cr.savepoint():
                return self.env['connect.contact.decision']._append([vals]).id
        except Exception:
            _logger.error(
                'Contact decision for %s %s (%s) could not be recorded.',
                vals.get('origin_key'), vals.get('channel'), vals.get('verdict'), exc_info=True)
            return 0

    @api.model
    def _record_execution(self, decision_id, carrier, resource, path):
        try:
            with self.env.cr.savepoint():
                self.env['connect.contact.execution']._append([{
                    'company_id': self.env.company.id,
                    'decision_id': decision_id or False,
                    'carrier': carrier,
                    'resource': resource,
                    'path': path,
                    'created_at': fields.Datetime.now(),
                }])
        except Exception:
            _logger.error('Contact execution for %s %s could not be recorded.', carrier, resource, exc_info=True)

    @api.model
    def _record_enforcement_change(self, row, before, after):
        self._write_decision({
            'company_id': row.company_id.id,
            'chain': 'admin',
            'kind': 'enforcement_change',
            'path': 'operation',
            'actor_uid': self.env.uid,
            'verdict': 'allow',
            'would_verdict': 'allow',
            'deny_class': row.deny_class,
            'detail': {'class': row.deny_class, 'before': before, 'after': after},
            'created_at': fields.Datetime.now(),
        })

    # ------------------------------------------------------------------
    # Sealing
    # ------------------------------------------------------------------

    @api.model
    def _cron_seal_ledger(self):
        """Chain unsealed decisions in id order, one company and chain at a time."""
        cr = self.env.cr
        cr.execute(
            "SELECT count(*) FROM connect_contact_decision WHERE chain_seq IS NULL "
            "AND created_at < (now() at time zone 'utc') - make_interval(mins => %s)",
            [UNSEALED_ALERT_MINUTES])
        late = cr.fetchone()[0]
        if late:
            _logger.error('%s contact decisions are unsealed after %s minutes.', late, UNSEALED_ALERT_MINUTES)
        cr.execute("SELECT DISTINCT company_id, chain FROM connect_contact_decision WHERE chain_seq IS NULL")
        hashed = self.env['connect.contact.decision']._ledger_hashed_fields
        skipped = False
        for company_id, chain in cr.fetchall():
            cr.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                ['connect.contact.ledger:%s:%s' % (company_id, chain)])
            if not cr.fetchone()[0]:
                skipped = True
                continue
            cr.execute(
                "SELECT chain_seq, row_hash FROM connect_contact_decision "
                "WHERE company_id = %s AND chain = %s AND chain_seq IS NOT NULL "
                "ORDER BY chain_seq DESC LIMIT 1", [company_id, chain])
            last = cr.fetchone() or (0, '')
            seq, prev = last
            cr.execute(
                "SELECT id, %s FROM connect_contact_decision "
                "WHERE company_id = %%s AND chain = %%s AND chain_seq IS NULL ORDER BY id"
                % ', '.join(hashed), [company_id, chain])
            for row in cr.dictfetchall():
                seq += 1
                body = canonical_json({name: row[name] for name in hashed})
                row_hash = hashlib.sha256(((prev or '') + body).encode()).hexdigest()
                cr.execute(
                    "UPDATE connect_contact_decision SET chain_seq = %s, prev_hash = %s, row_hash = %s, "
                    "sealed_at = now() at time zone 'utc' WHERE id = %s",
                    [seq, prev or None, row_hash, row['id']])
                prev = row_hash
        if skipped:
            wake_cron(self.env, 'connect.cron_contact_seal_ledger',
                      fields.Datetime.now() + timedelta(minutes=1))
        return True

    # ------------------------------------------------------------------
    # Wrappers on the composed classes
    # ------------------------------------------------------------------

    def _register_hook(self):
        res = super()._register_hook()
        self._wrap_message_send()
        self._wrap_sms_send()
        self._wrap_sms_api_class()
        self._wrap_category_methods()
        return res

    def _wrap_message_send(self):
        cls = type(self.env['connect.message'])
        original = cls.send
        if getattr(original, '_connect_contact_gate', False):
            return

        @functools.wraps(original)
        def send(self, recipient, body, res_id=None, res_model=None, outgoing_callerid=None, **kwargs):
            gate = self.env['connect.contact.gate']
            faults = []
            provider = ''
            try:
                with self.env.cr.savepoint():
                    provider = self.env['connect.settings']._get_message_provider()
            except UserError:
                pass
            except Exception as error:
                gate._note_fault('provider', error, faults)
            with gate._wrapper_admission(provider, 'sms', recipient, res_model, res_id, faults=faults):
                return original(self, recipient, body, res_id=res_id, res_model=res_model,
                                outgoing_callerid=outgoing_callerid, **kwargs)

        send._connect_contact_gate = True
        cls.send = send

    def _wrap_sms_send(self):
        cls = type(self.env['sms.sms'])
        original = cls._send_with_api
        if getattr(original, '_connect_contact_gate', False):
            return

        @functools.wraps(original)
        def _send_with_api(self, sms_api, unlink_failed=False, unlink_sent=True, raise_exception=False):
            remaining = self.env['connect.contact.gate']._admit_sms(self, sms_api)
            if not remaining:
                return None
            return original(remaining, sms_api, unlink_failed=unlink_failed,
                            unlink_sent=unlink_sent, raise_exception=raise_exception)

        _send_with_api._connect_contact_gate = True
        cls._send_with_api = _send_with_api

    def _wrap_sms_api_class(self):
        cls = type(self.env['res.company'])
        original = cls._get_sms_api_class
        if getattr(original, '_connect_contact_gate', False):
            return

        @functools.wraps(original)
        def _get_sms_api_class(self):
            return gated_sms_api_class(original(self))

        _get_sms_api_class._connect_contact_gate = True
        cls._get_sms_api_class = _get_sms_api_class

    def _wrap_category_methods(self):
        for model, method, category, basis in METHOD_CATEGORIES:
            if model not in self.env:
                continue
            cls = type(self.env[model])
            original = getattr(cls, method, None)
            if original is None or getattr(original, '_connect_contact_gate', False):
                continue
            setattr(cls, method, _category_wrapper(original, category, basis))

    # ------------------------------------------------------------------
    # SMS
    # ------------------------------------------------------------------

    @api.model
    def _sms_origin(self, sms_api):
        return 'sms_twilio' if type(sms_api).__name__.startswith('SmsApiTwilio') else 'iap'

    @api.model
    def _sms_sender(self, sms_api, number):
        company = getattr(sms_api, 'company', None)
        if self._sms_origin(sms_api) != 'sms_twilio' or company is None \
                or 'sms_twilio_number_ids' not in company._fields:
            return ''
        try:
            from odoo.addons.sms_twilio.tools.sms_twilio import get_twilio_from_number
        except ImportError:
            return ''
        return get_twilio_from_number(company, number).number or ''

    @api.model
    def _sms_source(self, sms_api, sms):
        """``(res_model, res_id, sender)`` of a queued text."""
        message = sms.mail_message_id
        return message.model, message.res_id, self._sms_sender(sms_api, sms.number)

    @api.model
    def _trace_lacks_refused(self):
        if 'mailing.trace' not in self.env:
            return False
        values = self.env['mailing.trace']._fields['failure_type'].get_values(self.env)
        return 'sms_contact_refused' not in values

    @api.model
    def _sms_failure_type(self, sms, code=None):
        """``sms_optout`` for a recipient who opted out, else ``sms_contact_refused``.

        A mailing text also takes ``sms_optout`` when the trace's selection
        lacks the gate's own value.
        """
        if code == 'recipient_opted_out':
            return 'sms_optout'
        tracker = sms.sms_tracker_id
        if self._trace_lacks_refused() and tracker and 'mailing_trace_id' in tracker._fields \
                and tracker.mailing_trace_id:
            return 'sms_optout'
        return 'sms_contact_refused'

    @api.model
    def _admit_sms(self, records, sms_api):
        """Decide each text of a queue send. Returns the texts to send."""
        origin = self._sms_origin(sms_api)
        company = getattr(sms_api, 'company', None) or self.env.company
        admitted = getattr(sms_api, '_connect_admitted', None)
        if admitted is None:
            admitted = sms_api._connect_admitted = set()
        refused = {}
        for sms in records:
            faults = []
            res_model, res_id, sender = self._guard(
                'sms_source', faults, self._sms_source, sms_api, sms, default=(None, None, ''))
            request = self._request(
                origin, 'sms', sms.number, 'wrapper', res_model, res_id,
                sender=sender, company=company, faults=faults)
            decision = self._decide(request)
            if decision['verdict'] == 'allow':
                admitted.add(sms.uuid)
            else:
                refused[sms] = decision
        for sms, decision in refused.items():
            sms.sudo()._update_sms_state_and_trackers(
                'error', failure_type=self._sms_failure_type(sms, decision['code']))
        return records.browse([sms.id for sms in records if sms not in refused])

    @api.model
    def _admit_sms_batch(self, sms_api, messages):
        """Fallback admission for a direct batch no queue send admitted."""
        origin = self._sms_origin(sms_api)
        company = getattr(sms_api, 'company', None) or self.env.company
        admitted = getattr(sms_api, '_connect_admitted', None) or set()
        kept, refused = [], []
        for message in messages:
            numbers = []
            for number in message.get('numbers', []):
                if number.get('uuid') in admitted:
                    numbers.append(number)
                    continue
                faults = []
                sender = self._guard(
                    'sms_source', faults, self._sms_sender, sms_api, number.get('number'), default='')
                request = self._request(
                    origin, 'sms', number.get('number'), 'fallback',
                    sender=sender, company=company, faults=faults)
                decision = self._decide(request)
                self._record_execution(decision['decision_id'], origin, 'sms_batch', 'fallback')
                if decision['verdict'] == 'allow':
                    numbers.append(number)
                else:
                    refused.append((number.get('uuid'), decision['code']))
            if numbers:
                kept.append(dict(message, numbers=numbers))
        return kept, refused


def _known_zone(name):
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return name != 'Etc/Unknown'


def _category_wrapper(original, category, basis):
    @functools.wraps(original)
    def wrapper(self, *args, **kwargs):
        with category_scope(category, basis):
            return original(self, *args, **kwargs)

    wrapper._connect_contact_gate = True
    wrapper._connect_contact_category = (category, basis)
    return wrapper


_GATED_API_CLASSES = {}


def gated_sms_api_class(api_class):
    """A subclass of ``api_class`` whose batch send admits every number no
    queue send admitted first. Cached per class."""
    if getattr(api_class, '_connect_contact_gate', False):
        return api_class
    gated = _GATED_API_CLASSES.get(api_class)
    if gated is None:
        def _send_sms_batch(self, messages, delivery_reports_url=False):
            gate = self.env['connect.contact.gate']
            kept, refused = gate._admit_sms_batch(self, messages)
            state = 'sms_optout' if gate._trace_lacks_refused() else 'sms_contact_refused'
            results = [{'uuid': uuid, 'state': 'sms_optout' if code == 'recipient_opted_out' else state}
                       for uuid, code in refused]
            if kept:
                results += super(gated, self)._send_sms_batch(kept, delivery_reports_url=delivery_reports_url)
            return results

        gated = type(api_class.__name__, (api_class,), {
            '_send_sms_batch': _send_sms_batch,
            '_connect_contact_gate': True,
            'PROVIDER_TO_SMS_FAILURE_TYPE': {
                **getattr(api_class, 'PROVIDER_TO_SMS_FAILURE_TYPE', {}),
                'sms_contact_refused': 'sms_contact_refused',
                'sms_optout': 'sms_optout',
            },
        })
        _GATED_API_CLASSES[api_class] = gated
    return gated
