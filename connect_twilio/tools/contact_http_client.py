"""The Twilio SDK's HTTP client, behind the contact gate.

Only four POST resources create contact: Messages, Calls, Conference
Participants, and a Calls update whose inline instructions dial someone new.
Every other request goes to the SDK's own client untouched.
"""
import logging
import re
from urllib.parse import urlsplit

from twilio.http import HttpClient

from odoo.addons.connect.tools import contact_twiml
from odoo.addons.connect.tools.contact_contract import (
    ContactRefused, Hit, admission, commitment, normalize_destination,
)

_logger = logging.getLogger(__name__)

_ACCOUNT = r'^/2010-04-01/Accounts/[^/]+'
RESOURCES = (
    ('messages', re.compile(_ACCOUNT + r'/Messages\.json$')),
    ('calls', re.compile(_ACCOUNT + r'/Calls\.json$')),
    ('participants', re.compile(_ACCOUNT + r'/Conferences/[^/]+/Participants\.json$')),
    ('call_update', re.compile(_ACCOUNT + r'/Calls/[^/]+\.json$')),
)
INTERNAL_PREFIXES = ('client:', 'app:')


def classify(method, uri):
    """The contact resource a request creates, or ''."""
    if (method or '').upper() != 'POST':
        return ''
    parts = urlsplit(uri or '')
    host = (parts.hostname or '').lower()
    if host != 'twilio.com' and not host.endswith('.twilio.com'):
        return ''
    for name, pattern in RESOURCES:
        if pattern.match(parts.path):
            return name
    return ''


def message_channel(data):
    """The channel of a Messages create: whatsapp, mms or sms."""
    if (data.get('To') or '').lower().startswith('whatsapp:'):
        return 'whatsapp'
    return 'mms' if data.get('MediaUrl') else 'sms'


class ContactHttpClient(HttpClient):
    """Wraps the SDK's client: decides each contact request, then delegates."""

    def __init__(self, env, inner):
        self.env = env
        self.inner = inner

    @property
    def logger(self):
        return self.inner.logger

    @logger.setter
    def logger(self, value):
        self.inner.logger = value

    @property
    def is_async(self):
        return self.inner.is_async

    @property
    def timeout(self):
        return self.inner.timeout

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def request(self, method, uri, params=None, data=None, headers=None, auth=None,
                timeout=None, allow_redirects=False):
        resource = classify(method, uri)
        if resource:
            self._admit_guarded(resource, dict(data or {}))
        return self.inner.request(
            method, uri, params=params, data=data, headers=headers, auth=auth,
            timeout=timeout, allow_redirects=allow_redirects)

    # ------------------------------------------------------------------

    def _tenant_domains(self):
        return self.env['connect.twilio.domain'].sudo().search([]).mapped('domain_name')

    def _is_internal(self, to, tenant):
        low = (to or '').strip().lower()
        if low.startswith(INTERNAL_PREFIXES):
            return True
        if low.startswith(('sip:', 'sips:')):
            return contact_twiml._sip_host(low) in tenant
        return False

    def _contact(self, resource, data, tenant):
        """``(channel, to, destinations, hits)`` for one request."""
        to = data.get('To') or ''
        hits = []
        if resource == 'messages':
            return message_channel(data), to, [to], hits
        destinations = []
        if resource != 'call_update' and to and not self._is_internal(to, tenant):
            destinations.append(to)
        channel = 'whatsapp' if to.lower().startswith('whatsapp:') else 'call'
        twiml = data.get('Twiml')
        if twiml:
            parsed = contact_twiml.destinations(twiml, tenant)
            if not parsed.ok:
                hits.append(Hit('twiml_unparsed', (('resource', resource),)))
            for found in parsed.destinations:
                destinations.append(found.value)
                if found.channel == 'whatsapp':
                    channel = 'whatsapp'
        return channel, to, destinations, hits

    def _admit_guarded(self, resource, data):
        """Decide one contact request in a savepoint.

        A refusal leaves the savepoint before it is raised, so the savepoint
        is released and keeps what the refusal wrote. When the admission
        faults, the request is decided again from its own ``To`` and ``From``,
        with the fault recorded as an observed ``gate_error``.
        """
        refused = None
        try:
            with self.env.cr.savepoint():
                try:
                    self._admit(resource, data)
                except ContactRefused as refusal:
                    refused = refusal
        except Exception as error:
            _logger.error('Twilio %s admission failed (%s); deciding it from its To and From.',
                          resource, type(error).__name__, exc_info=True)
            self._admit_after_fault(resource, data, error)
        if refused is not None:
            raise refused

    def _admit_after_fault(self, resource, data, error):
        """Decide a request whose admission faulted, through every stage.

        An honoured revocation or another enforced hit refuses it, and so
        does the fault itself on an AI call. On every other channel the fault
        is recorded and the request goes ahead.
        """
        env = self.env
        gate = env['connect.contact.gate']
        to = data.get('To') or ''
        if resource == 'messages':
            channel = message_channel(data)
        else:
            channel = 'whatsapp' if to.lower().startswith('whatsapp:') else 'call'
        sender = (data.get('From') or '').replace('whatsapp:', '')
        admitted = admission()
        if admitted is not None and admitted.channel == 'ai_voice' and channel == 'call':
            channel = 'ai_voice'
        path = 'wrapper' if admitted is not None else 'fallback'
        request = gate._request(
            'twilio', channel, to, path,
            admitted.res_model if admitted else None, admitted.res_id if admitted else None,
            sender=sender, company=env['res.company'].browse(admitted.company_id) if admitted else None,
            detail=(('resource', resource),), faults=(('twilio_admission', type(error).__name__),))
        decision = gate._decide(request, raising=True)
        gate._record_execution(decision['decision_id'], 'twilio', resource, path)

    def _admit(self, resource, data):
        env = self.env
        gate = env['connect.contact.gate']
        tenant = self._tenant_domains()
        channel, to, destinations, hits = self._contact(resource, data, tenant)
        if hits:
            _logger.error('Twilio %s instructions could not be read for their destinations.', resource)
        sender = (data.get('From') or '').replace('whatsapp:', '')
        admitted = admission()
        if admitted is not None:
            key = gate._commitment_key()
            coverage = list(hits)
            for value in destinations:
                if normalize_destination(value) != admitted.e164:
                    coverage.append(Hit('token_mismatch', (
                        ('resource', resource),
                        ('destination', commitment(key, normalize_destination(value) or value) if key else ''),
                    )))
            if admitted.channel == 'ai_voice' and channel == 'call':
                # An AI call keeps its channel, category and callee, so the
                # carrier request is decided by the same AI stages.
                channel = 'ai_voice'
            request = gate._request(
                'twilio', channel, admitted.to, 'wrapper', admitted.res_model, admitted.res_id,
                category=admitted.category if channel == 'ai_voice' else None,
                sender=sender, company=env['res.company'].browse(admitted.company_id),
                detail=(('resource', resource),) + (admitted.detail if channel == 'ai_voice' else ()))
            decision = gate._decide(request, raising=True, coverage_hits=coverage)
            gate._record_execution(decision['decision_id'], 'twilio', resource, 'wrapper')
            return
        if not destinations:
            if hits:
                request = gate._request('twilio', channel, '', 'fallback', sender=sender,
                                        detail=(('resource', resource),))
                decision = gate._decide(request, raising=True, coverage_hits=hits)
                gate._record_execution(decision['decision_id'], 'twilio', resource, 'fallback')
            return
        for value in destinations:
            request = gate._request('twilio', channel, value, 'fallback', sender=sender,
                                    detail=(('resource', resource),))
            decision = gate._decide(request, raising=True, coverage_hits=hits)
            gate._record_execution(decision['decision_id'], 'twilio', resource, 'fallback')
