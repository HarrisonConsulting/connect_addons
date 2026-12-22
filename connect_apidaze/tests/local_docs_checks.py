"""Run without Odoo: python -m unittest discover -s connect_apidaze/tests -p 'local_docs_checks.py' -v

The two documents a reader opens: the Apps page an administrator reads, in an administrator's words and
nothing the sanitizer would strip, and the map a developer reads, short, in the present tense, naming only
words that exist.
"""
import ast
from pathlib import Path
import re
import sys
import types
import unittest

# Load only production tools, without executing the addon's Odoo imports.
ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType('apidaze_docs_local')
package.__path__ = [str(ROOT / 'tools')]
sys.modules['apidaze_docs_local'] = package
from apidaze_docs_local import words

sys.path.insert(0, str(Path(__file__).resolve().parent))
from local_words_checks import JARGON, VENDORS, found_in

PAGE = ROOT / 'static' / 'description' / 'index.html'
MAP = ROOT / 'CLAUDE.md'
MAX_LINES = 300
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
TASK = re.compile(r'\bT\d{4,5}\b|\btask\s*#?\d{4,5}\b|project_sharing/\d+', re.IGNORECASE)
WORD_NAME = re.compile(r'\bwords\.([A-Z][A-Z0-9_]*[A-Z0-9])\b')


def visible_text(html):
    return re.sub(r'<[^>]+>', ' ', html)


class LocalDocsChecks(unittest.TestCase):
    def test_the_apps_page_uses_an_administrators_words(self):
        html = PAGE.read_text()
        self.assertGreater(len(visible_text(html)), 1500)
        self.assertEqual(found_in(visible_text(html), JARGON + VENDORS), [])

    def test_the_apps_page_survives_the_sanitizer_and_loads_nothing(self):
        html = PAGE.read_text()
        self.assertNotRegex(html, r'(?i)<\s*(style|script|link|meta|iframe|img)\b')
        self.assertNotRegex(html, r'(?i)\b(src|href)\s*=\s*["\']?\s*(https?:)?//')
        self.assertNotRegex(html, r'(?i)https?://|url\(|@import')

    def test_the_icon_is_128_square(self):
        data = (PAGE.parent / 'icon.png').read_bytes()
        self.assertEqual(data[:8], b'\x89PNG\r\n\x1a\n')
        self.assertEqual((int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')), (128, 128))

    def test_the_map_is_short_and_holds_no_history(self):
        text = MAP.read_text()
        self.assertLess(len(text.splitlines()), MAX_LINES)
        self.assertEqual(DATE.findall(text), [])
        self.assertEqual(TASK.findall(text), [])
        self.assertEqual(found_in(text, VENDORS), [])

    def test_the_map_keeps_the_anchors_source_cites(self):
        text = MAP.read_text()
        for anchor in ('The clone-only crash gate', 'The callback dispatch order', 'The wire map',
                       'The authority model'):
            self.assertIn(anchor, text)

    def test_every_word_the_map_names_exists(self):
        names = set(WORD_NAME.findall(MAP.read_text()))
        self.assertGreater(len(names), 5)
        self.assertEqual(sorted(name for name in names if not hasattr(words, name)), [])

    def test_the_apps_page_names_every_step_of_both_setup_screens(self):
        text = ' '.join(visible_text(PAGE.read_text()).split())
        for path in ('onboarding.py', 'person_onboarding.py'):
            source = (ROOT / 'wizard' / path).read_text()
            steps = ast.literal_eval(re.search(r'^STEPS = (\[.*\])$', source, re.MULTILINE).group(1))
            for _key, label in steps:
                self.assertIn(label.split('\u00b7')[1].strip().replace('Confirm', 'Add this person'), text, label)

    def test_the_map_holds_no_claim_the_code_contradicts(self):
        text = MAP.read_text()
        for stale in ('rings_first', 'number seat as the handset', 'hangs up on nobody', 'PROVEN', 'bench',
                      'qualification', 'fixture', '[PAPER]', 'P5'):
            self.assertNotIn(stale, text)

    def test_the_scan_finds_what_it_looks_for(self):
        self.assertTrue(TASK.search('see task 12345') and TASK.search('T16826'))
        self.assertIsNone(TASK.search('port 4062 and lock 16827'))
        self.assertTrue(DATE.search('on 2026-11-24'))
        self.assertEqual(WORD_NAME.findall('words.ONE_SEAT and words.NO_SEAT.'), ['ONE_SEAT', 'NO_SEAT'])


if __name__ == '__main__':
    unittest.main()
