# -*- coding: utf-8 -*-
import contextlib
from unittest.mock import patch

from odoo.tests import TransactionCase

from ..models import contact_gate
from ..tools import contact_contract
from ..tools.contact_contract import COMMITMENT_KEY_PARAM, KILL_SWITCH_PARAM, commitment


class ContactCommon(TransactionCase):
    """Gate tests. A refusal's own cursor wraps the test cursor here, so every
    row a test makes is rolled back with it."""

    def setUp(self):
        super().setUp()
        self.gate = self.env['connect.contact.gate']
        self.gate._ensure_install_state(self.env.company)
        self.key = self.env['ir.config_parameter'].sudo().get_param(COMMITMENT_KEY_PARAM)
        self.registry_enter_test_mode()

    # ------------------------------------------------------------------

    def subject(self, e164):
        return commitment(self.key, e164)

    def request(self, origin='iap', channel='sms', to='+12025550001', path='wrapper', **kwargs):
        return self.gate._request(origin, channel, to, path, **kwargs)

    def decisions(self, **domain):
        rows = self.env['connect.contact.decision'].sudo().search(
            [(k, '=', v) for k, v in domain.items()], order='id')
        return rows

    def refusal(self, call, *args, **kwargs):
        """The decision of the ``ContactRefused`` that ``call`` raises.

        A plain try, not assertRaises: its savepoint rollback would take the
        refusal's committed row with it.
        """
        try:
            call(*args, **kwargs)
        except contact_contract.ContactRefused as refused:
            return refused.decision
        self.fail('%s was not refused' % getattr(call, '__name__', call))

    def hits(self, decision):
        row = self.env['connect.contact.decision'].sudo().browse(decision['decision_id'])
        return [(h['code'], h['deny_class']) for h in row.detail['hits']]

    def set_state(self, deny_class, state, company=None):
        company = company or self.env.company
        row = self.env['connect.contact.enforcement'].sudo().search(
            [('company_id', '=', company.id), ('deny_class', '=', deny_class)])
        row._set_state(state)

    def blacklist(self, number):
        return self.env['phone.blacklist'].sudo().create({'number': number})

    def revoke(self, sender, line, text, channel='sms', source='twilio', external_id=None):
        self._seq = getattr(self, '_seq', 0) + 1
        return self.env['connect.contact.revocation']._record_intake(
            self.env.company, source, external_id or 'SM%s%s' % (self.id().split('.')[-1], self._seq),
            sender, line, channel, text)

    @contextlib.contextmanager
    def kill_switch(self):
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param(KILL_SWITCH_PARAM, '1')
        try:
            yield
        finally:
            icp.set_param(KILL_SWITCH_PARAM, False)

    @contextlib.contextmanager
    def honour(self, ref, origins, channels, reader, source='contact_revocation'):
        row = contact_contract.register_honoured_revocation(
            ref, origins, channels, source, 'test scope', 'test', reader)
        try:
            yield row
        finally:
            contact_contract._HONOUR_MAP.pop(ref, None)

    def no_unregistered_raise(self):
        return patch.object(contact_gate, 'unregistered_code_raises', return_value=False)
