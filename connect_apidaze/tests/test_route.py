"""The router on its own: no database, no carrier, and nothing here says what a carrier does."""
from xml.etree.ElementTree import fromstring

from odoo.tests import BaseCase, tagged

from ..tools.client import ProviderError
from ..tools.policy import browser_identity, inbound_step, park, wss_url
from ..tools.route import FALL_THROUGH, Stage, falls_through, next_stage, ring_seconds

CAN = Stage(('+12025550001',))
CANNOT = Stage()
BROWSER = Stage(browsers=(7,))


@tagged('post_install', '-at_install')
class TestRoute(BaseCase):
    def test_the_first_step_that_can_ring_comes_first(self):
        self.assertEqual(next_stage([CAN, CAN]), 0)
        self.assertEqual(next_stage([CANNOT, CAN]), 1)

    def test_a_step_that_cannot_ring_is_passed_by(self):
        self.assertEqual(next_stage([CAN, CANNOT, CAN], 0), 2)

    def test_past_the_end_there_is_nothing(self):
        self.assertIsNone(next_stage([]))
        self.assertIsNone(next_stage([CANNOT]))
        self.assertIsNone(next_stage([CAN], 0))
        self.assertIsNone(next_stage([CAN, CANNOT], 0))
        self.assertIsNone(next_stage([CAN], 5))

    def test_it_never_goes_back(self):
        self.assertIsNone(next_stage([CAN, CANNOT], 1))
        self.assertEqual(next_stage([CAN, CAN, CAN], 1), 2)

    def test_only_the_words_for_nobody_took_it_move_on(self):
        self.assertEqual(FALL_THROUGH, {'NO_ANSWER', 'BUSY'})
        for word in FALL_THROUGH:
            self.assertTrue(falls_through(word))
        for word in ('SUCCESS', 'ANSWER', 'exiting', 'unreadable', 'no_answer', '', None):
            self.assertFalse(falls_through(word), word)

    def test_a_step_rings_what_it_asks_within_the_limit(self):
        self.assertEqual(ring_seconds(0, 30), 30)
        self.assertEqual(ring_seconds(None, 30), 30)
        self.assertEqual(ring_seconds(-5, 30), 30)
        self.assertEqual(ring_seconds(12, 30), 12)
        self.assertEqual(ring_seconds(45, 30), 30)

    def test_one_step_is_all_a_script_ever_holds(self):
        work = fromstring(inbound_step('+12025550199', 10, 60, numbers=['+12025550001'], last=False)).find('work')
        self.assertEqual([child.tag for child in work], ['dial'])
        self.assertEqual(work.find('dial').attrib, {
            'timeout': '10', 'max-call-duration': '60', 'caller-id-number': '12025550199'})

    def test_the_last_step_hangs_up(self):
        work = fromstring(inbound_step('+12025550199', 10, 60, seats=['agent@sip.invalid'])).find('work')
        self.assertEqual([child.tag for child in work], ['dial', 'hangup'])

    def test_a_group_is_one_dial_of_several_sip_phones(self):
        work = fromstring(inbound_step(
            '+12025550199', 10, 60, seats=['one@sip.invalid', 'two@sip.invalid'])).find('work')
        self.assertEqual([(child.tag, child.text) for child in work.find('dial')],
                         [('sipaccount', 'one@sip.invalid'), ('sipaccount', 'two@sip.invalid')])
        self.assertEqual(len(work.findall('dial')), 1)

    def test_inbound_step_rings_sip_phones_and_numbers(self):
        work = fromstring(inbound_step(
            '+12025550199', 10, 60, seats=['one@sip.invalid'], numbers=['+12025550001'])).find('work')
        self.assertEqual([(child.tag, child.text) for child in work.find('dial')],
                         [('sipaccount', 'one@sip.invalid'), ('number', '12025550001')])
        self.assertEqual([child.tag for child in work], ['dial', 'hangup'])
        work = fromstring(inbound_step('+12025550199', 10, 60, seats=['one@sip.invalid'], last=False)).find('work')
        self.assertEqual([child.tag for child in work], ['dial'])

    def test_an_address_that_is_not_a_sip_address_is_never_put_in_a_script(self):
        for bad in ('one', 'sip:one@sip.invalid', 'one@sip.invalid;transport=tls', 'o ne@sip.invalid',
                    'one@@sip.invalid', '<one@sip.invalid>', '', None, 7):
            with self.subTest(bad=bad), self.assertRaises(ProviderError) as caught:
                inbound_step('+12025550199', 10, 60, seats=[bad])
            self.assertEqual(caught.exception.code, 'unexpected_shape')

    def test_a_stage_keeps_browser_seats_apart_from_sip_phones(self):
        """A stage holds browser seats in a field of their own, last, and empty by default."""
        self.assertEqual(Stage._fields, ('phones', 'people', 'endpoint', 'ring', 'forward', 'voicemail', 'browsers'))
        self.assertEqual(Stage().browsers, ())
        self.assertEqual(Stage(('+12025550001',), browsers=(7,)).phones, ('+12025550001',))

    def test_a_step_with_a_browser_seat_can_ring(self):
        """A step is ringable by a browser seat alone, and people with nothing to ring are still passed by."""
        self.assertEqual(next_stage([BROWSER]), 0)
        self.assertEqual(next_stage([CANNOT, BROWSER, CAN], 0), 1)
        self.assertEqual(next_stage([BROWSER, CAN], 0), 1)
        self.assertIsNone(next_stage([BROWSER], 0))
        self.assertIsNone(next_stage([Stage(people=object())]))

    def test_a_park_script_holds_the_room_and_a_hangup_after_it(self):
        """A parked caller hears ringback, waits in one named conference, and is hung up on when it ends."""
        work = fromstring(park('ab12cd34')).find('work')
        self.assertEqual([(child.tag, child.text) for child in work],
                         [('ringback', None), ('conference', 'ab12cd34'), ('hangup', None)])

    def test_a_browser_identity_names_its_person_and_a_region_names_its_host(self):
        """The identity is the person's id, and each region has its own host."""
        self.assertEqual(browser_identity(42), 'browser-42')
        self.assertEqual(wss_url('EU-WEST'), 'wss://webrtc.eu2.apidaze.io:4062')
        self.assertEqual(len({wss_url(region) for region in ('US-EAST', 'US-WEST', 'EU-CENTRAL', 'EU-WEST', 'AP-SOUTHEAST')}), 5)
