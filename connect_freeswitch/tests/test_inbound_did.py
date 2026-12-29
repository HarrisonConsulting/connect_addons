# -*- coding: utf-8 -*-
"""Tests for inbound DID routing in connect_freeswitch.

The rendered dialplan regex must match the FreeSWITCH-side
``destination_number`` regardless of whether the trunk delivers the DID with or
without a leading ``+``, and the record lookup must tolerate the same mismatch.
"""
import re

from odoo.tests import tagged, new_test_user
from odoo.tests.common import HttpCase, TransactionCase


def _expression(dialplan_xml):
    """Extract the regex from ``expression="..."`` in a rendered dialplan."""
    m = re.search(r'expression="([^"]+)"', dialplan_xml)
    assert m, "no condition expression rendered:\n%s" % dialplan_xml
    return m.group(1)


@tagged("post_install", "-at_install", "connect_freeswitch", "inbound_did")
class TestInboundDidRouting(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Number = cls.env["connect.freeswitch.number"]

    # ------------------------------------------------------------------
    # Rendered regex matches both +/no-+ forms of the destination_number
    # ------------------------------------------------------------------

    def test_regex_stored_with_plus_matches_both_forms(self):
        num = self.Number.create({"phone_number": "+41215121140"})
        expr = _expression(num.generate_dialplan({}))
        # Trunk may send either form; both must match the rendered regex.
        self.assertTrue(re.match(expr, "41215121140"))
        self.assertTrue(re.match(expr, "+41215121140"))
        # A different number must NOT match.
        self.assertIsNone(re.match(expr, "41215121141"))

    def test_regex_stored_without_plus_matches_both_forms(self):
        num = self.Number.create({"phone_number": "41215121140"})
        expr = _expression(num.generate_dialplan({}))
        self.assertTrue(re.match(expr, "41215121140"))
        self.assertTrue(re.match(expr, "+41215121140"))
        self.assertIsNone(re.match(expr, "4121512114"))

    def test_render_sets_number_id_and_no_strict_undefined(self):
        # A bare number (no destination) renders the 404 branch but must still
        # render every template variable (StrictUndefined would raise otherwise).
        num = self.Number.create({"phone_number": "+15550001111"})
        xml = num.generate_dialplan({})
        self.assertIn("odoo_call_direction=inbound", xml)
        self.assertIn("odoo_number_id=%s" % num.id, xml)
        self.assertIn('name="did_15550001111"', xml)

    # ------------------------------------------------------------------
    # _find_by_did tolerates the +/no-+ mismatch in both directions
    # ------------------------------------------------------------------

    def test_find_by_did_stored_with_plus_found_without(self):
        num = self.Number.create({"phone_number": "+41215121140"})
        self.assertEqual(self.Number._find_by_did("41215121140").id, num.id)

    def test_find_by_did_stored_without_plus_found_with(self):
        num = self.Number.create({"phone_number": "41215121140"})
        self.assertEqual(self.Number._find_by_did("+41215121140").id, num.id)

    def test_find_by_did_exact_match_takes_precedence(self):
        num = self.Number.create({"phone_number": "+41215121140"})
        self.assertEqual(self.Number._find_by_did("+41215121140").id, num.id)

    def test_find_by_did_unmatched_returns_empty(self):
        self.assertFalse(self.Number._find_by_did("99999999999"))

    def test_find_by_did_empty_returns_empty(self):
        self.assertFalse(self.Number._find_by_did(""))


@tagged("post_install", "-at_install", "connect_freeswitch", "inbound_did")
class TestInboundDidCallerName(TransactionCase):
    """Issue #9: the inbound DID dialplan sets effective_caller_id_name to the
    matched partner's name, so the WebRTC softphone shows the contact instead
    of a bare number. The caller number arrives in the mod_xml_curl dialplan
    request params (Caller-Caller-ID-Number)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # phone_sanitized / get_partner_by_number normalize against the main
        # company country; pin CH so '079 500 09 92' == '+41795000992'.
        cls.env["res.company"].browse(1).country_id = cls.env.ref("base.ch")
        cls.partner = cls.env["res.partner"].with_context(
            no_clear_cache=True).create({
                "name": "Ada Lovelace",
                "phone": "079 500 09 92",
            })
        cls.odoo_user = new_test_user(cls.env, login="fs_did_caller_name")
        cls.user = cls.env["connect.user"].with_context(
            no_clear_cache=True).create({
                "user": cls.odoo_user.id,
                "originate_provider": "freeswitch",
            })
        cls.exten = cls.env["connect.freeswitch.exten"].create({
            "number": "7010",
            "model": "connect.user",
            "res_id": cls.user.id,
        })
        cls.user.freeswitch_exten = cls.exten
        cls.number = cls.env["connect.freeswitch.number"].create({
            "phone_number": "+41215121140",
            "destination": "user",
            "user": cls.user.id,
        })

    def test_matched_partner_name_injected(self):
        xml = self.number.generate_dialplan(
            {"Caller-Caller-ID-Number": "+41795000992"})
        self.assertIn(
            'data="effective_caller_id_name=Ada Lovelace"', xml)

    def test_unknown_caller_no_injection(self):
        xml = self.number.generate_dialplan(
            {"Caller-Caller-ID-Number": "+41799999999"})
        self.assertNotIn("effective_caller_id_name=", xml)

    def test_no_caller_param_no_injection(self):
        # Existing callers pass {}; StrictUndefined must not raise and no
        # caller name is injected.
        xml = self.number.generate_dialplan({})
        self.assertNotIn("effective_caller_id_name=", xml)


@tagged("post_install", "-at_install", "connect_freeswitch", "inbound_did")
class TestInboundCallerName(HttpCase):
    """The name on the ringing phone, asked for as FreeSWITCH asks: with a token and no user."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.token = "caller-name-token-caller-name-token"
        cls.env["connect.settings"].sudo().set_param("freeswitch_webhook_token", cls.token)
        cls.main = cls.env["res.company"].search([], order="id", limit=1)
        cls.main.country_id = cls.env.ref("base.us")
        cls.env["connect.freeswitch.number"].create({"phone_number": "+12605550100"})
        cls.env["res.partner"].create({"name": "Named Caller", "phone": "+12605550142"})

    def _ring(self, caller, called="2605550100"):
        reply = self.url_open("/freeswitch/xml", data={
            "section": "dialplan", "Hunt-Context": "public", "Hunt-Destination-Number": "+1" + called,
            "Caller-Caller-ID-Number": caller,
        }, headers={"Authorization": "Bearer " + self.token})
        self.assertEqual(reply.status_code, 200)
        self.assertIn('name="did_1%s"' % called, reply.text)
        return reply.text

    def test_a_caller_is_named_however_the_number_is_written(self):
        for caller in ("+12605550142", "12605550142", "2605550142"):
            with self.subTest(caller=caller):
                self.assertIn("Named Caller", self._ring(caller))

    def test_a_number_several_people_hold(self):
        people = self.env["res.partner"].create([
            {"name": "Shared One", "phone": "+12605550143"}, {"name": "shared  one", "phone": "+12605550143"}])
        self.assertIn("Shared One", self._ring("2605550143"))
        people[1].name = "Shared Two"
        text = self._ring("2605550143")
        self.assertNotIn("Shared One", text)
        self.assertNotIn("Shared Two", text)

    def _agent_abroad(self):
        abroad = self.env["res.company"].create({"name": "Abroad", "country_id": self.env.ref("base.uk").id})
        user = new_test_user(self.env, login="abroad-agent", company_id=abroad.id, company_ids=[(6, 0, abroad.ids)])
        self.env["res.partner"].create({"name": "Named Abroad", "phone": "+442079460018"})
        return self.env["connect.user"].with_context(no_twilio_create=True).create({"user": user.id})

    def _flow_on(self, called, **values):
        flow = self.env["connect.freeswitch.callflow"].create({"name": "Main line", **values})
        self.env["connect.freeswitch.number"].create(
            {"phone_number": "+1" + called, "destination": "callflow", "callflow": flow.id})
        return flow

    def test_the_company_called_gives_the_country(self):
        self.env["connect.freeswitch.number"].create(
            {"phone_number": "+12605550101", "destination": "user", "user": self._agent_abroad().id})
        self.assertIn("Named Abroad", self._ring("02079460018", called="2605550101"))

    def test_a_call_flow_names_the_caller_however_the_number_is_written(self):
        user = new_test_user(self.env, login="home-agent", company_id=self.main.id, company_ids=[(6, 0, self.main.ids)])
        agent = self.env["connect.user"].with_context(no_twilio_create=True).create({"user": user.id})
        self._flow_on("2605550102", ring_users=[(6, 0, agent.ids)])
        self._flow_on("2605550103")
        for called in ("2605550102", "2605550103"):
            for caller in ("+12605550142", "12605550142", "2605550142"):
                with self.subTest(called=called, caller=caller):
                    self.assertIn("Named Caller", self._ring(caller, called=called))

    def test_the_company_a_call_flow_rings_gives_the_country(self):
        self._flow_on("2605550104", ring_users=[(6, 0, self._agent_abroad().ids)])
        for caller in ("+442079460018", "442079460018", "02079460018"):
            with self.subTest(caller=caller):
                self.assertIn("Named Abroad", self._ring(caller, called="2605550104"))

    def test_the_company_a_menu_leads_to_gives_the_country(self):
        exten = self.env["connect.freeswitch.exten"].create(
            {"number": "7044", "model": "connect.user", "res_id": self._agent_abroad().id})
        self._flow_on("2605550105", gather_input=True, choices=[(0, 0, {"choice_digits": "1", "exten": exten.id})])
        self.assertIn("Named Abroad", self._ring("02079460018", called="2605550105"))
