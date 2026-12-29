# -*- coding: utf-8 -*-
"""The carrier contract as the source states it, and the rules that guard it."""

import re
import shutil
import tempfile
from pathlib import Path

from odoo.tests import BaseCase, tagged

from . import carrier_source

ANSWERS = """PROVIDER = 'one'
QUEUES = ('not_studied', 'Nobody has looked.')
ANSWERS = {%s}
"""


@tagged('post_install', '-at_install')
class TestCarrierSource(BaseCase):

    def test_the_source_meets_the_contract(self):
        """Every carrier in this checkout, installed here or not."""
        self.assertFalse([
            '%s %s %s: %s' % problem for problem in carrier_source.read().problems()])

    def test_the_phone_helper_lists_the_offered_steps(self):
        """The browser unit tests cannot read the table, so their list is held to it."""
        source = carrier_source.read()
        helper = source.root / 'connect/static/tests/unit/helpers/single_line_phone.js'
        listed = re.search(r'ALL_CAPABILITIES = Object\.fromEntries\(\[(.*?)\]',
                           helper.read_text(encoding='utf-8'), re.S).group(1)
        self.assertEqual(set(re.findall(r'"(\w+)"', listed)),
                         set(source.contract['step_names']('softphone')))


@tagged('post_install', '-at_install')
class TestCarrierSourceRules(BaseCase):
    """Each rule against a small checkout that breaks it."""

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.write(carrier_source.CONTRACT,
                   (carrier_source.ROOT / carrier_source.CONTRACT).read_text(encoding='utf-8'))
        for module, depends in (('connect', []), ('connect_one', ['connect'])):
            self.write('%s/__manifest__.py' % module, repr({'name': module, 'depends': depends}))

    def write(self, path, text):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def carrier(self, methods='pass', answers='', model='connect.channel'):
        self.write('connect_one/models/carrier.py',
                   'class C(models.AbstractModel):\n    _inherit = %r\n    %s\n' % (model, methods))
        self.write('connect_one/carrier_answers.py', ANSWERS % answers)

    def found(self):
        return {(problem.rule, problem.where) for problem in carrier_source.Source(self.root).problems()}

    def test_a_step_nobody_answers(self):
        self.carrier()
        self.assertIn(('unanswered', 'hold'), self.found())
        self.assertNotIn(('unanswered', 'offer_leg'), self.found(), 'one answer covers the queue steps')

    def test_an_answer_beside_an_implementation(self):
        self.carrier('def _softphone_hold_one(self, payload): pass',
                     "'hold': ('cannot', 'It cannot.')")
        self.assertIn(('contradiction', 'hold'), self.found())

    def test_a_signature_that_differs(self):
        self.carrier('def _softphone_hold_one(self, payload, extra=None): pass')
        self.assertIn(('signature', 'hold'), self.found())
        self.carrier('def _softphone_hold_one(self, payload): pass')
        self.assertNotIn(('signature', 'hold'), self.found())

    def test_a_step_core_does_not_ask_for(self):
        self.carrier('def _softphone_juggle_one(self, payload): pass', "'dance': ('cannot', 'No.')")
        found = self.found()
        self.assertIn(('unknown-step', 'connect_one/models/carrier.py:3'), found)
        self.assertIn(('unknown-step', 'dance'), found)

    def test_a_step_on_the_wrong_model(self):
        self.carrier('def _softphone_hold_one(self, payload): pass', model='connect.call')
        self.assertIn(('unknown-step', 'connect_one/models/carrier.py:3'), self.found())

    def test_a_carrier_without_answers(self):
        self.write('connect_one/models/carrier.py',
                   "class C(models.AbstractModel):\n    _inherit = 'connect.channel'\n"
                   '    def _softphone_hold_one(self, payload): pass\n')
        self.assertIn(('no-answers', 'connect_one/models/carrier.py:3'), self.found())

    def test_answers_that_cannot_be_read(self):
        self.carrier(answers="'hold': ('someday', 'Later.'), 'resume': ('build', 'Soon.'), "
                             "'forward': ('cannot', ''), 'forward': ('cannot', '')")
        found = self.found()
        for name in ('hold', 'resume', 'forward'):
            self.assertIn(('bad-answer', name), found)
        self.assertIn(('twice', 'connect_one/carrier_answers.py'), found)

    def test_one_answer_for_queues_ends_when_queues_begin(self):
        self.carrier('\n    '.join(
            'def _carrier_%s_one(self, %s): pass' % (step.name, step.args)
            for step in carrier_source.read().steps if step.kind == 'required'),
            model='connect.carrier')
        found = self.found()
        self.assertIn(('queues-answered', 'QUEUES'), found)
        self.assertIn(('unanswered', 'offer_leg'), found)

    def test_a_step_nothing_leads_to(self):
        """A row needs a core method that asks for it and a way to reach that method."""
        self.carrier()
        self.assertIn(('no-entry', 'hold'), self.found())
        core = ("class C(models.Model):\n    _inherit = 'connect.channel'\n"
                '    def hold_softphone_call(self, payload):\n        return self.take(%r)\n')
        self.write('connect/models/channel.py', core % 'nothing')
        self.assertIn(('not-asked', 'hold'), self.found())
        self.write('connect/models/channel.py', core % 'hold')
        self.assertIn(('unreached', 'hold'), self.found())
        self.write('connect/static/src/phone.js', 'orm.call("connect.channel", "hold_softphone_call")')
        self.assertNotIn(('unreached', 'hold'), self.found())

    def test_a_name_that_presses_nothing(self):
        """A string that spells a method, and a button or a call on another
        model, leave the step unreached."""
        self.carrier()
        self.write('connect/models/channel.py',
                   "class C(models.Model):\n    _inherit = 'connect.channel'\n"
                   "    def hold_softphone_call(self, payload):\n        return self.take('hold')\n\n"
                   '    @http.route()\n    def offered(self):\n'
                   "        return self.capabilities['hold_softphone_call']\n")
        self.assertIn(('unreached', 'hold'), self.found())
        view = ('<odoo><record id="v" model="ir.ui.view"><field name="model">%s</field>'
                '<field name="arch" type="xml"><form><button name="hold_softphone_call" type="object"/>'
                '</form></field></record></odoo>')
        self.write('connect/views/channel.xml', view % 'connect.call')
        self.write('connect/static/src/phone.js', 'orm.call("connect.call", "hold_softphone_call")')
        self.assertIn(('unreached', 'hold'), self.found())
        self.write('connect/views/channel.xml', view % 'connect.channel')
        self.assertNotIn(('unreached', 'hold'), self.found())

    def test_core_asking_for_a_carrier_by_name(self):
        """A filter, a call, a module's name and a view's condition each count."""
        self.carrier()
        self.write('connect/models/settings.py',
                   "VOICES = [('provider', '=', 'one')]\n"
                   "CRON = 'connect_one.ir_cron_close'\n"
                   "def adapter(self):\n    return self._adapter('one')\n")
        self.write('connect/views/settings.xml',
                   "<odoo>\n<!-- provider == 'one' -->\n"
                   '<field name="key" invisible="provider != \'one\'"/>\n</odoo>')
        self.assertEqual(
            sorted((where, line) for where, line, _named in
                   carrier_source.Source(self.root).names_in_core()),
            [('connect/models/settings.py', 1), ('connect/models/settings.py', 2),
             ('connect/models/settings.py', 4), ('connect/views/settings.xml', 3)])

    def test_two_rows_of_one_name(self):
        """The later row would otherwise replace the earlier one unnoticed."""
        contract = (carrier_source.ROOT / carrier_source.CONTRACT).read_text(encoding='utf-8')
        self.write(carrier_source.CONTRACT, contract + '\nSTEPS += (STEPS[0],)\n')
        self.assertIn(('twice', 'verify'), self.found())

    def test_built_and_waiting_for_a_live_call(self):
        self.carrier('def _carrier_leg_state_one(self, leg_ref): pass\n'
                     '    def _carrier_unsupervise_one(self, task, leg_ref): pass',
                     model='connect.carrier')
        self.write('connect_one/models/proven.py', "ONE_PROVEN = frozenset(('leg_state',))\n")
        source = carrier_source.Source(self.root)
        states = {name: source.cell(source.carriers['one'], source.by_name[name]).state
                  for name in ('leg_state', 'unsupervise', 'offer_leg')}
        self.assertEqual(states, {
            'leg_state': 'works', 'unsupervise': 'proof', 'offer_leg': 'not_studied'})
