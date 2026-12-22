"""Run without Odoo: python -m unittest discover -s connect_apidaze/tests -p 'local_words_checks.py' -v

What a customer reads, scanned from the files: tools/words.py, the two setup screens, the Settings
block and the plan, phone and call forms. None may use the developer's words, and none of the
module's user-facing source names an AI vendor or model. The same scan runs inside Odoo on the
processed views, in test_onboarding.py.
"""
from pathlib import Path
import re
import sys
import types
import unittest
from xml.etree.ElementTree import fromstring

# Load only production tools, without executing the addon's Odoo imports.
ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType('apidaze_words_local')
package.__path__ = [str(ROOT / 'tools')]
sys.modules['apidaze_words_local'] = package
from apidaze_words_local import words

# Whole words, in any case. A customer never reads these.
JARGON = ('proof', 'P0', 'P1', 'P2', 'P3', 'intent', 'qualification', 'DTMF', 'digits',
          'evidence', 'fixture', 'capability', 'carrier', 'bench', 'APIdaze')
# Names of AI vendors and models, which a customer's screen never carries: the module names none.
VENDORS = ('GPT', 'OpenAI', 'Gemini')
# The customer's screens, by the record that holds each one.
SCREENS = {
    'wizard/onboarding_views.xml': ('view_apidaze_onboarding_form',),
    'wizard/person_onboarding_views.xml': ('view_apidaze_person_onboarding_form',),
    'wizard/outbound_switch_views.xml': ('view_apidaze_outbound_switch_form',),
    'views/res_config_settings_views.xml': ('res_config_settings_view_form_connect_apidaze',),
    'views/config_views.xml': ('view_connect_apidaze_config_form', 'view_connect_apidaze_config_list',
                               'view_connect_apidaze_endpoint_form', 'view_connect_apidaze_endpoint_list',
                               'view_connect_apidaze_endpoint_search'),
    'views/intent_views.xml': ('view_connect_apidaze_intent_form', 'view_connect_apidaze_intent_list'),
}
ATTRIBUTES = ('string', 'placeholder', 'confirm', 'title', 'help', 'alt')
# Source that may hold a name because it is not read by anyone as a message.
SKIPPED = ('tests', '__pycache__', 'logs')
SKIPPED_FILES = ('CLAUDE.md',)


def found_in(text, names):
    """Which NAMES occur as whole words. A vendor is a capitalised name, so only those match in case.

    A file called CLAUDE.md is a file name and addresses no model, so it is left out of the text first.
    """
    text = text.replace('CLAUDE.md', '')
    return sorted({name for name in names
                   if re.search(r'(?<![A-Za-z0-9])%s(?![A-Za-z0-9])' % re.escape(name), text,
                                0 if name in VENDORS else re.IGNORECASE)})


def visible(node):
    """What a person can read in a view: its text, and the words in its attributes."""
    found = [text.strip() for text in node.itertext() if text.strip()]
    for item in node.iter():
        found += [item.get(name) for name in ATTRIBUTES if item.get(name)]
    return '\n'.join(found)


def arch(path, record):
    root = fromstring((ROOT / path).read_text())
    for item in root.iter('record'):
        if item.get('id') == record:
            return next(field for field in item if field.get('name') == 'arch')
    raise AssertionError('%s has no record %s' % (path, record))


class LocalWordsChecks(unittest.TestCase):
    def constants(self):
        values = []
        for name, value in vars(words).items():
            if name.isupper() and isinstance(value, str):
                values.append(value)
            elif name.isupper() and isinstance(value, dict):
                values += list(value.values())
        return values

    def test_the_words_file_holds_no_jargon_and_no_vendor(self):
        strings = self.constants()
        self.assertGreater(len(strings), 30)
        self.assertEqual(found_in('\n'.join(strings), JARGON + VENDORS), [])

    def test_every_screen_is_free_of_jargon_and_vendors(self):
        read = 0
        for path, records in SCREENS.items():
            for record in records:
                with self.subTest(path=path, record=record):
                    text = visible(arch(path, record))
                    read += len(text)
                    self.assertEqual(found_in(text, JARGON + VENDORS), [])
        self.assertGreater(read, 3000, 'The scan read next to nothing, so it is not looking.')

    def test_the_scan_finds_what_it_looks_for(self):
        self.assertEqual(found_in('A proof, a Carrier, P1 and an Evidence file; ask OpenAI.', JARGON + VENDORS),
                         ['OpenAI', 'P1', 'carrier', 'evidence', 'proof'])
        self.assertEqual(found_in('See CLAUDE.md, and the openai package.', VENDORS), [])
        self.assertEqual(found_in('Three-digit codes, and proofreading, and Geminids, are fine.', JARGON + VENDORS), [])
        self.assertEqual(found_in(visible(fromstring('<form string="A proof"><div>Hello</div></form>')), JARGON),
                         ['proof'])

    def test_no_user_facing_source_names_a_vendor_or_a_model(self):
        hits = {}
        for path in sorted(ROOT.rglob('*')):
            relative = path.relative_to(ROOT)
            if (not path.is_file() or path.suffix not in ('.py', '.xml', '.js', '.csv', '.sql')
                    or any(part in SKIPPED for part in relative.parts) or path.name in SKIPPED_FILES):
                continue
            names = found_in(path.read_text(errors='replace'), VENDORS)
            if names:
                hits[str(relative)] = names
        self.assertEqual(hits, {})

    def test_every_status_and_state_has_words(self):
        self.assertEqual(set(words.ACCOUNT_WORDS), {'ok', 'attention', 'address', 'credentials', 'connection',
                                                    'refused', 'unreachable', 'unclear', 'skipped'})
        self.assertEqual(list(words.TURN_ON_WORDS), ['account', 'phone'])
        for text in self.constants():
            self.assertTrue(text.strip() and text == text.strip())

    def test_could_not_reach_is_said_only_for_a_connection_that_failed(self):
        said = [state for state, text in words.ACCOUNT_WORDS.items() if 'could not reach' in text.lower()]
        self.assertEqual(said, ['unreachable'])

    def test_the_seat_words_name_a_sip_phone(self):
        for text in (words.NO_SEAT, words.MANY_SEATS, words.TURN_ON_WORDS['phone']):
            self.assertIn('SIP phone', text)
        for name in ('ONE_SEAT', 'RING_GONE', 'ANSWERED_ELSEWHERE'):
            self.assertTrue(getattr(words, name).strip(), name)
        self.assertEqual(words.RING_GONE, 'That call is no longer ringing for you.')

    def test_a_number_in_a_note_is_its_last_four_digits(self):
        for template in (words.CALLER_NOTE, words.PERSON_CALLER_NOTE, words.PHONE_SET, words.PERSON_PHONE_SET,
                         words.PERSON_ADDED):
            self.assertNotRegex(template, r'\d{5,}')
        self.assertIn('%(number)s', words.CALLER_NOTE)

    def test_a_sip_address_is_named_whole_and_a_removed_phone_check_leaves_no_words(self):
        for template in (words.PHONE_SET, words.PERSON_PHONE_SET, words.PERSON_ADDED):
            self.assertIn('%(phone)s', template)
        for name in ('PHONE_CHECK_STATUS', 'PERSON_CHECK_STATUS', 'PHONE_CONFIRMED', 'PHONE_CHECK_TEXT',
                     'CALL_CONFIRM_TEXT', 'INTERNET_PHONE', 'PHONE_ON_PLAN', 'NOT_CONFIRMED', 'HEALTH_WORDS',
                     'STALE_HEALTH', 'PROOF_CONFIRM_TEXT', 'BROWSER_WAITS', 'BENCH_ONLY'):
            self.assertFalse(hasattr(words, name), name)


if __name__ == '__main__':
    unittest.main()
