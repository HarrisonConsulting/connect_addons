# -*- coding: utf-8 -*-
"""Working-schedule routing on inbound DIDs.

The schedule is evaluated per call in generate_dialplan(): while it is open
the regular destination fields route the call, while it is closed the
closed_* fields take over.
"""
from datetime import datetime

import pytz

from odoo.tests import tagged, new_test_user
from odoo.tests.common import HttpCase


@tagged("post_install", "-at_install", "connect_freeswitch", "schedule_routing")
class TestScheduleRouting(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Number = cls.env["connect.freeswitch.number"]

        def make_user(login, exten_number):
            odoo_user = new_test_user(cls.env, login=login)
            user = cls.env["connect.user"].with_context(
                no_clear_cache=True).create({"user": odoo_user.id})
            exten = cls.env["connect.freeswitch.exten"].create({
                "number": exten_number,
                "model": "connect.user",
                "res_id": user.id,
            })
            user.freeswitch_exten = exten
            return user

        cls.day_user = make_user("fs_sched_day", "7021")
        cls.night_user = make_user("fs_sched_night", "7022")

        # Open around the clock, and open never: the hour the test runs at does not matter.
        cls.open_schedule = cls.env["connect.schedule"].create({
            "name": "Open Schedule", "timezone": "UTC",
            "line_ids": [(0, 0, {"day_of_week": str(day), "start_hour": 0.0, "end_hour": 24.0}) for day in range(7)],
        })
        cls.closed_schedule = cls.env["connect.schedule"].create({"name": "Closed Schedule", "timezone": "UTC"})

        cls.number = cls.Number.create({
            "phone_number": "+41215121140",
            "destination": "user",
            "user": cls.day_user.id,
            "closed_destination": "user",
            "closed_user": cls.night_user.id,
        })

    def _add_holiday_today(self, schedule):
        schedule.holiday_ids = [(0, 0, {"name": "Holiday", "date": datetime.now(pytz.UTC).date()})]

    def test_schedule_disabled_routes_to_available(self):
        xml = self.number.generate_dialplan({})
        self.assertIn('data="7021 XML default"', xml)
        self.assertNotIn("speak", xml)

    def test_open_schedule_routes_to_available(self):
        self.number.write({
            "schedule_enabled": True,
            "schedule_id": self.open_schedule.id,
        })
        xml = self.number.generate_dialplan({})
        self.assertIn('data="7021 XML default"', xml)
        self.assertNotIn("speak", xml)

    def test_closed_schedule_routes_to_unavailable(self):
        self.number.write({
            "schedule_enabled": True,
            "schedule_id": self.closed_schedule.id,
        })
        xml = self.number.generate_dialplan({})
        self.assertIn('data="7022 XML default"', xml)
        self.assertNotIn('data="7021 XML default"', xml)
        self.assertNotIn("speak", xml)

    def test_holiday_routes_to_unavailable(self):
        self.number.write({
            "schedule_enabled": True,
            "schedule_id": self.open_schedule.id,
        })
        self._add_holiday_today(self.open_schedule)
        xml = self.number.generate_dialplan({})
        self.assertIn('data="7022 XML default"', xml)
        self.assertNotIn('data="7021 XML default"', xml)

    def test_freeswitch_is_answered_for_a_number_with_a_schedule(self):
        token = "schedule-token-schedule-token"
        self.env["connect.settings"].sudo().set_param("freeswitch_webhook_token", token)
        for schedule, target in ((self.open_schedule, "7021"), (self.closed_schedule, "7022")):
            with self.subTest(schedule=schedule.name):
                self.number.write({"schedule_enabled": True, "schedule_id": schedule.id})
                reply = self.url_open("/freeswitch/xml", data={
                    "section": "dialplan", "Hunt-Context": "public",
                    "Hunt-Destination-Number": "+41215121140",
                }, headers={"Authorization": "Bearer " + token})
                self.assertEqual(reply.status_code, 200)
                self.assertIn('data="%s XML default"' % target, reply.text)

    def test_the_button_opens_the_schedule(self):
        self.number.write({"schedule_enabled": True, "schedule_id": self.open_schedule.id})
        action = self.number.action_view_schedule_slots()
        self.assertEqual((action["res_model"], action["res_id"]), ("connect.schedule", self.open_schedule.id))

    def test_closed_without_destination_404(self):
        self.number.write({
            "schedule_enabled": True,
            "schedule_id": self.closed_schedule.id,
            "closed_destination": False,
            "closed_user": False,
        })
        xml = self.number.generate_dialplan({})
        self.assertIn('application="respond" data="404"', xml)

    def test_closed_destination_cleared_on_type_change(self):
        self.assertTrue(self.number.closed_user)
        self.number.write({"closed_destination": "callflow"})
        self.assertFalse(self.number.closed_user)
