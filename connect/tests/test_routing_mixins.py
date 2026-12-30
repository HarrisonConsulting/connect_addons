# -*- coding: utf-8 -*-
"""Twilio and VoiceTel routing models behave the same through the connect mixins."""
import unittest

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.connect.models.routing.languages import TTS_LANGUAGES

PROVIDERS = ('twilio', 'voicetel')

MIXINS = {
    'exten': 'connect.exten.mixin',
    'callflow': 'connect.callflow.mixin',
    'number': 'connect.number.mixin',
    'outgoing_callerid': 'connect.callerid.mixin',
    'user_callflow': 'connect.user.callflow.mixin',
    'message_configuration': 'connect.message.configuration.mixin',
}


@tagged('post_install', '-at_install')
class TestRoutingMixins(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        missing = [p for p in PROVIDERS if 'connect.%s.exten' % p not in cls.env]
        if missing:
            raise unittest.SkipTest('provider modules not installed: %s' % ', '.join(missing))
        odoo_user = new_test_user(cls.env, login='routing_mixin_user')
        vals = {'user': odoo_user.id}
        for name in ('sip_enabled', 'client_enabled', 'voicetel_sip_enabled'):
            if name in cls.env['connect.user']._fields:
                vals[name] = False
        cls.connect_user = cls.env['connect.user'].with_context(
            no_clear_cache=True, no_twilio_create=True, no_voicetel_create=True).create(vals)

    def _model(self, provider, noun):
        return self.env['connect.%s.%s' % (provider, noun)]

    def _each(self, check):
        """Run `check(provider)` for every provider and return the results."""
        results = {}
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                results[provider] = check(provider)
        return results

    def test_provider_models_inherit_the_mixins(self):
        for provider in PROVIDERS:
            for noun, mixin in MIXINS.items():
                with self.subTest(provider=provider, noun=noun):
                    model = self._model(provider, noun)
                    self.assertTrue(issubclass(type(model), self.env.registry[mixin]))
                    self.assertLessEqual(set(self.env[mixin]._fields), set(model._fields))

    def test_mixin_fields_are_declared_only_on_the_mixin(self):
        for provider in PROVIDERS:
            module = 'connect_%s' % provider
            for noun, mixin in MIXINS.items():
                shared = set(self.env[mixin]._fields) - set(self.env['base']._fields)
                model = self._model(provider, noun)
                for cls in type(model).__mro__:
                    if cls.__dict__.get('_module') != module:
                        continue
                    redeclared = {
                        field.name for field in cls.__dict__.get('_field_definitions', ())
                    } & shared
                    self.assertFalse(redeclared, '%s redeclares %s' % (model._name, redeclared))

    def test_extension_links_its_destination_both_ways(self):
        def check(provider):
            callflow = self._model(provider, 'callflow').create({'name': 'Mixin Flow'})
            exten = self._model(provider, 'exten').create({
                'number': '97101', 'dst': '%s,%s' % (callflow._name, callflow.id)})
            self.assertEqual(callflow.exten, exten)
            self.assertEqual(exten.model_friendly, 'Call Flow')
            user_exten = self._model(provider, 'exten').create({
                'number': '97102', 'dst': 'connect.user,%s' % self.connect_user.id})
            field = user_exten._user_exten_field()
            self.assertEqual(self.connect_user[field], user_exten)
            return field
        fields_by_provider = self._each(check)
        self.assertEqual(fields_by_provider, {p: '%s_exten' % p for p in PROVIDERS})

    def test_duplicate_number_is_refused_with_one_message(self):
        def check(provider):
            callflow = self._model(provider, 'callflow').create({'name': 'Mixin Flow'})
            Exten = self._model(provider, 'exten')
            Exten.create({'number': '97201', 'dst': '%s,%s' % (callflow._name, callflow.id)})
            with self.assertRaises(ValidationError) as caught:
                Exten.create({'number': '97201'})
            Exten.create({'number': '97202'})
            with self.assertRaises(ValidationError) as orphan:
                Exten.create({'number': '97202'})
            return str(caught.exception), str(orphan.exception)
        messages = self._each(check)
        self.assertEqual(messages['twilio'], messages['voicetel'])
        self.assertIn('Extension 97201 already exists and points to Mixin Flow', messages['twilio'][0])
        self.assertIn('with no destination set', messages['twilio'][1])

    def test_repair_restores_a_lost_back_link(self):
        def check(provider):
            callflow = self._model(provider, 'callflow').create({'name': 'Mixin Flow'})
            exten = self._model(provider, 'exten').create({
                'number': '97301', 'dst': '%s,%s' % (callflow._name, callflow.id)})
            callflow.exten = False
            exten._repair_dst_links()
            self.assertEqual(callflow.exten, exten)
            exten.dst = False
            self.assertFalse(callflow.exten)
            return True
        self._each(check)

    def test_callflow_shares_languages_and_hints(self):
        def check(provider):
            callflow = self._model(provider, 'callflow').create({
                'name': 'Mixin Flow', 'gather_input_type': 'speech', 'gather_hints': ' sales '})
            self.assertEqual(callflow._get_language_selection(), list(TTS_LANGUAGES))
            self.assertEqual(callflow.language, 'en-US')
            hints = callflow._get_gather_hints()
            callflow.gather_input_type = 'dtmf'
            return hints, callflow._get_gather_hints()
        self.assertEqual(self._each(check), {p: ('sales', None) for p in PROVIDERS})

    def test_callerid_validation_is_shared(self):
        def check(provider):
            CallerId = self._model(provider, 'outgoing_callerid')
            callerid = CallerId.create({'friendly_name': 'Front desk', 'number': '+15550109701'})
            with self.assertRaises(ValidationError) as caught:
                CallerId.create({'friendly_name': 'Bad', 'number': '555-0109'})
            with self.assertRaises(ValidationError) as unvalidated:
                callerid.is_default = True
            return callerid.status, callerid.name, str(caught.exception), str(unvalidated.exception)
        results = self._each(check)
        self.assertEqual(results['twilio'], results['voicetel'])
        self.assertEqual(results['twilio'][:2], ('not validated', '+15550109701 "Front desk"'))
