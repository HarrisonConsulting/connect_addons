# -*- coding: utf-8 -*-
"""Pure tests for tools/speech_presence.py.

A stdlib unittest script. It imports nothing from Odoo and loads the tool by
file path, so it runs where Odoo is not installed:

    python3 -I connect_enterprise/tests/speech_presence_pure.py -v

tests/__init__.py does not import it. The Odoo test case in
test_voicemail_speech_presence.py covers the same rules through the model.
"""

import ast
import hashlib
import importlib.util
import json
import os
import random
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, '..', 'tools', 'speech_presence.py')
DATA = os.path.join(HERE, 'data')
RESPONSES = os.path.join(DATA, 'responses')

spec = importlib.util.spec_from_file_location('speech_presence_under_test', TOOL)
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

PROVIDER = 'llm_provider-x-gdo-speech-presence'
PLAIN = 'x-gdo-speech-presence'


class Body:
    """What the transcription client returns: text, segments and any extra field."""

    def __init__(self, text='', extra=None):
        self.text = text
        self.model_extra = extra


class Raw:
    """What with_raw_response.create returns: headers and parse()."""

    def __init__(self, body=None, headers=None, parse_error=None):
        self._body = body
        self.headers = headers if headers is not None else {}
        self._parse_error = parse_error

    def parse(self):
        if self._parse_error:
            raise self._parse_error
        return self._body


def presence_body(det='speech', conf=0.9, reason='speech', **overrides):
    out = {
        'schema': 'gdo.speech_presence/1', 'determination': det, 'confidence': conf, 'reason': reason,
        'rule': 'D2', 'decoded': True, 'text_suppressed': False,
        'evidence': {
            'audio': {'duration_s': 5.0, 'peak_dbfs': -9.5, 'digital_silence': False},
            'vad': {'speech_ms': 3000, 'max_prob': 0.97, 'segments': 2},
            'decode': {'max_no_speech_prob': 0.04, 'phrase_matches': ['thank you'],
                       'suppressed_text': 'x' * 400, 'veto': False},
            'params': {'threshold': 0.5},
        },
    }
    out.update(overrides)
    return out


def header(det='speech', conf='0.90', reason='speech', suppressed='0', sm='3000', vp='0.97',
           pk='-9.5', ns='0.04', v='1'):
    return 'v=%s;d=%s;c=%s;r=%s;s=%s;sm=%s;vp=%s;pk=%s;ns=%s' % (
        v, det, conf, reason, suppressed, sm, vp, pk, ns)


def ok(result, source, det):
    return result is not None and result.get('status') == 'ok' and result['source'] == source \
        and result['determination'] == det


class TestModuleShape(unittest.TestCase):
    def test_imports_are_stdlib_json_and_re_only(self):
        with open(TOOL, encoding='utf-8') as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, 'relative import in tools/speech_presence.py')
                imported.add((node.module or '').split('.')[0])
        self.assertLessEqual(imported, {'json', 're'})

    def test_loading_does_not_import_odoo(self):
        self.assertNotIn('odoo', sys.modules)

    def test_schema_hash_is_pinned(self):
        with open(os.path.join(DATA, 'speech_presence.v1.schema.json'), 'rb') as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()
        with open(os.path.join(DATA, 'speech_presence.v1.schema.sha256'), encoding='utf-8') as handle:
            pinned = handle.read().split()
        self.assertEqual(pinned[0], digest)
        self.assertEqual(pinned[1], 'speech_presence.v1.schema.json')


class TestParse(unittest.TestCase):
    def test_absent_is_none(self):
        self.assertIsNone(sp.parse(Raw(Body('hello'), {'content-type': 'application/json'})))
        self.assertIsNone(sp.parse(Raw(Body('hello', {}), {})))
        self.assertIsNone(sp.parse(Raw(None, None)))
        self.assertIsNone(sp.parse(object()))

    def test_body_via_model_extra(self):
        raw = Raw(Body('hi', {'speech_presence': presence_body('speech', 0.93)}))
        got = sp.parse(raw)
        self.assertTrue(ok(got, 'body', 'speech'))
        self.assertEqual(got['confidence'], 0.93)
        self.assertEqual(got['reason'], 'speech')
        self.assertIs(got['text_suppressed'], False)

    def test_body_via_attribute(self):
        body = Body('hi')
        body.model_extra = None
        body.speech_presence = presence_body('no_speech', 0.99, 'digital_silence', text_suppressed=True)
        got = sp.parse(Raw(body))
        self.assertTrue(ok(got, 'body', 'no_speech'))
        self.assertIs(got['text_suppressed'], True)

    def test_body_as_plain_dict(self):
        got = sp.parse(Raw({'text': 'hi', 'speech_presence': presence_body('speech')}))
        self.assertTrue(ok(got, 'body', 'speech'))

    def test_body_value_as_json_text(self):
        body = Body('hi', {'speech_presence': json.dumps(presence_body('speech'))})
        self.assertTrue(ok(sp.parse(Raw(body)), 'body', 'speech'))

    def test_provider_header(self):
        got = sp.parse(Raw(Body('x'), {PROVIDER: header('no_speech', '0.93', 'vad_no_speech', ns='-')}))
        self.assertTrue(ok(got, 'provider_header', 'no_speech'))
        self.assertEqual(got['confidence'], 0.93)
        self.assertEqual(got['reason'], 'vad_no_speech')

    def test_plain_header(self):
        got = sp.parse(Raw(Body('x'), {PLAIN: header('speech')}))
        self.assertTrue(ok(got, 'header', 'speech'))

    def test_header_names_are_case_insensitive(self):
        for name in ('LLM_PROVIDER-X-GDO-SPEECH-PRESENCE', 'Llm_Provider-X-Gdo-Speech-Presence'):
            got = sp.parse(Raw(Body('x'), {name: header('no_speech')}))
            self.assertTrue(ok(got, 'provider_header', 'no_speech'), name)
        got = sp.parse(Raw(Body('x'), {'X-Gdo-Speech-Presence': header('speech')}))
        self.assertTrue(ok(got, 'header', 'speech'))

    def test_header_from_a_mapping_that_only_offers_items(self):
        class Items:
            def items(self):
                return [('X-GDO-Speech-Presence', header('speech'))]
        self.assertTrue(ok(sp.parse(Raw(Body('x'), Items())), 'header', 'speech'))

    def test_header_compact_evidence(self):
        got = sp.parse(Raw(Body('x'), {PROVIDER: header(
            'no_speech', '0.93', 'vad_no_speech', suppressed='1', sm='0', vp='0.07', pk='-52.1', ns='-')}))
        self.assertIs(got['text_suppressed'], True)
        evidence = got['evidence']
        self.assertEqual(evidence['vad']['speech_ms'], 0)
        self.assertEqual(evidence['vad']['max_prob'], 0.07)
        self.assertEqual(evidence['audio']['peak_dbfs'], -52.1)
        self.assertIsNone(evidence['decode']['max_no_speech_prob'])

    def test_precedence_body_then_provider_then_plain(self):
        raw = Raw(Body('x', {'speech_presence': presence_body('speech', 0.5)}),
                  {PROVIDER: header('speech', '0.6'), PLAIN: header('speech', '0.7')})
        got = sp.parse(raw)
        self.assertEqual((got['source'], got['confidence']), ('body', 0.5))
        raw = Raw(Body('x'), {PROVIDER: header('speech', '0.6'), PLAIN: header('speech', '0.7')})
        got = sp.parse(raw)
        self.assertEqual((got['source'], got['confidence']), ('provider_header', 0.6))

    def test_disagreement_is_a_conflict(self):
        for raw in (
            Raw(Body('x', {'speech_presence': presence_body('speech')}), {PROVIDER: header('no_speech')}),
            Raw(Body('x'), {PROVIDER: header('speech'), PLAIN: header('no_speech')}),
            Raw(Body('x', {'speech_presence': presence_body('no_speech')}), {PLAIN: header('could_not_ascertain')}),
        ):
            got = sp.parse(raw)
            self.assertEqual(got['status'], 'conflict')
            self.assertNotIn('determination', got)
            self.assertGreaterEqual(len(got['sources']), 2)
            self.assertTrue(all(item['determination'] in sp.DETERMINATIONS for item in got['sources']))

    def test_agreeing_sources_are_not_a_conflict(self):
        raw = Raw(Body('x', {'speech_presence': presence_body('no_speech')}), {PROVIDER: header('no_speech')})
        self.assertTrue(ok(sp.parse(raw), 'body', 'no_speech'))

    def test_unknown_schema_is_unreadable(self):
        for schema in ('gdo.speech_presence/2', 'gdo.speech_presence/', '', None, 1):
            got = sp.parse(Raw(Body('x', {'speech_presence': presence_body(schema=schema)})))
            self.assertEqual(got['status'], 'unreadable', schema)
            self.assertEqual(got['sources'], ['body'])

    def test_unknown_value_is_unreadable(self):
        for det in ('maybe', 'NO_SPEECH', '', None, ['speech'], 7):
            got = sp.parse(Raw(Body('x', {'speech_presence': presence_body(determination=det)})))
            self.assertEqual(got['status'], 'unreadable', det)
        for conf in (-0.1, 1.1, 'high', None, True, float('nan'), float('inf')):
            got = sp.parse(Raw(Body('x', {'speech_presence': presence_body(confidence=conf)})))
            self.assertEqual(got['status'], 'unreadable', conf)

    def test_malformed_headers_are_unreadable(self):
        for value in (
            header(v='2'), header(det='maybe'), header(conf='1.5'), header(conf='-0.2'), header(conf='nan'),
            header(conf='abc'), 'garbage', '', 'v=1', 'v=1;d=speech;d=no_speech;c=0.5', 'v=1;d=speech;c=0.5;sm',
            header() + ';' + 'x=' + 'y' * 600, header(reason='réson'), 'v=1;d=speech;c=0.9;r=Bad Reason!',
        ):
            got = sp.parse(Raw(Body('x'), {PROVIDER: value}))
            self.assertEqual(got['status'], 'unreadable', value)
            self.assertEqual(got['sources'], ['provider_header'])

    def test_unreadable_source_does_not_hide_a_readable_one(self):
        raw = Raw(Body('x', {'speech_presence': presence_body(schema='gdo.speech_presence/9')}),
                  {PROVIDER: header('no_speech')})
        got = sp.parse(raw)
        self.assertTrue(ok(got, 'provider_header', 'no_speech'))
        self.assertEqual(got['unreadable_sources'], ['body'])

    def test_body_that_cannot_be_read_does_not_hide_a_header(self):
        raw = Raw(None, {PROVIDER: header('speech')}, parse_error=ValueError('not json'))
        self.assertTrue(ok(sp.parse(raw), 'provider_header', 'speech'))

    def test_a_missing_reason_is_not_invented(self):
        got = sp.parse(Raw(Body('x'), {PROVIDER: 'v=1;d=no_speech;c=0.9'}))
        self.assertIsNone(got['reason'])
        vals = sp.derive('', got, None)
        self.assertEqual(vals['voicemail_transcription_state'], 'no_speech')
        self.assertFalse(vals['voicemail_speech_reason'])
        body = presence_body('speech', 0.9)
        del body['reason']
        vals = sp.derive('Hello.', sp.parse(Raw(Body('x', {'speech_presence': body}))), None)
        self.assertEqual(vals['voicemail_transcription_state'], 'transcribed')
        self.assertFalse(vals['voicemail_speech_reason'])

    def test_unknown_reason_is_kept_as_a_safe_token(self):
        got = sp.parse(Raw(Body('x', {'speech_presence': presence_body(reason='new_reason_later')})))
        self.assertEqual(got['reason'], 'new_reason_later')

    def test_compact_evidence_keeps_scalars_and_drops_text_and_bulk(self):
        raw = Raw(Body('x', {'speech_presence': presence_body()}))
        evidence = sp.parse(raw)['evidence']
        self.assertEqual(evidence['vad'], {'speech_ms': 3000, 'max_prob': 0.97, 'segments': 2})
        self.assertEqual(evidence['audio']['peak_dbfs'], -9.5)
        self.assertEqual(evidence['decode']['phrase_matches'], ['thank you'])
        self.assertNotIn('suppressed_text', evidence['decode'])
        self.assertLess(len(json.dumps(evidence)), 4096)

    def test_compact_evidence_survives_hostile_shapes(self):
        bomb = presence_body()
        bomb['evidence'] = {'audio': 'x' * 10000, 'vad': [1] * 1000, 'decode': {'phrase_matches': ['p' * 500] * 100,
                            'veto': {'a': {'b': 1}}}, 'params': {str(i): i for i in range(5000)}, 'junk': 1}
        got = sp.parse(Raw(Body('x', {'speech_presence': bomb})))
        self.assertEqual(got['status'], 'ok')
        self.assertLess(len(json.dumps(got['evidence'])), 4096)

    def test_parse_never_raises(self):
        class Broken:
            @property
            def headers(self):
                raise RuntimeError('boom')

            def parse(self):
                raise RuntimeError('boom')
        for raw in (Broken(), Raw(Body('x', {'speech_presence': 5})), Raw(Body('x', {'speech_presence': None}),
                    {PROVIDER: None}), Raw(Body('x'), {PROVIDER: 12}), Raw(Body('x'), {7: 'v=1'})):
            sp.parse(raw)


class TestDerive(unittest.TestCase):
    def presence(self, det, conf=0.9, reason='speech', **extra):
        return sp.parse(Raw(Body('x', {'speech_presence': presence_body(det, conf, reason, **extra)})))

    def test_error_is_failed(self):
        vals = sp.derive('', None, 'Error code: 429')
        self.assertEqual(vals['voicemail_transcription_state'], 'failed')
        self.assertEqual(vals['voicemail_transcription_error'], 'Error code: 429')
        self.assertFalse(vals['voicemail_speech_presence'])
        self.assertNotIn('voicemail_transcript', vals)

    def test_error_wins_over_a_determination(self):
        vals = sp.derive('text', self.presence('no_speech', 0.9, 'vad_no_speech'), 'timeout')
        self.assertEqual(vals['voicemail_transcription_state'], 'failed')
        self.assertFalse(vals['voicemail_speech_presence'])

    def test_no_speech_drops_invented_text_into_evidence(self):
        presence = sp.parse(Raw(Body('x'), {PROVIDER: header('no_speech', '0.93', 'vad_no_speech')}))
        vals = sp.derive(' Teksting av Nicolai Winther. ', presence, None)
        self.assertEqual(vals['voicemail_transcription_state'], 'no_speech')
        self.assertEqual(vals['voicemail_transcript'], '')
        self.assertEqual(vals['voicemail_speech_presence'], 'no_speech')
        self.assertEqual(vals['voicemail_speech_confidence'], 0.93)
        self.assertEqual(vals['voicemail_speech_reason'], 'vad_no_speech')
        self.assertFalse(vals['voicemail_transcription_error'])
        evidence = vals['voicemail_speech_evidence']
        self.assertEqual(evidence['source'], 'provider_header')
        self.assertEqual(evidence['connect_suppressed_text'], 'Teksting av Nicolai Winther.')

    def test_no_speech_with_no_text_still_records_the_key(self):
        presence = self.presence('no_speech', 0.99, 'digital_silence', text_suppressed=True)
        vals = sp.derive('', presence, None)
        self.assertEqual(vals['voicemail_transcription_state'], 'no_speech')
        self.assertEqual(vals['voicemail_transcript'], '')
        self.assertEqual(vals['voicemail_speech_evidence']['connect_suppressed_text'], '')

    def test_no_speech_text_is_bounded(self):
        vals = sp.derive('word ' * 5000, self.presence('no_speech', 0.9, 'vad_no_speech'), None)
        self.assertLessEqual(len(vals['voicemail_speech_evidence']['connect_suppressed_text']), 4000)
        self.assertEqual(vals['voicemail_transcript'], '')

    def test_speech_with_text_is_transcribed(self):
        vals = sp.derive(' Call me back. ', self.presence('speech', 0.91, 'quiet_speech'), None)
        self.assertEqual(vals['voicemail_transcription_state'], 'transcribed')
        self.assertEqual(vals['voicemail_transcript'], 'Call me back.')
        self.assertEqual(vals['voicemail_speech_presence'], 'speech')
        self.assertEqual(vals['voicemail_speech_confidence'], 0.91)
        self.assertEqual(vals['voicemail_speech_reason'], 'quiet_speech')
        self.assertFalse(vals['voicemail_transcription_error'])
        self.assertNotIn('connect_suppressed_text', vals['voicemail_speech_evidence'])

    def test_speech_with_empty_text_is_could_not_ascertain(self):
        for text in ('', '   ', None, '\n'):
            vals = sp.derive(text, self.presence('speech', 0.91), None)
            self.assertEqual(vals['voicemail_transcription_state'], 'could_not_ascertain', repr(text))
            self.assertEqual(vals['voicemail_speech_presence'], 'could_not_ascertain')
            self.assertEqual(vals['voicemail_speech_reason'], 'speech_without_transcript')
            self.assertEqual(vals['voicemail_transcript'], '')

    def test_server_could_not_ascertain_keeps_text(self):
        presence = self.presence('could_not_ascertain', 0.4, 'weak_voice_activity')
        vals = sp.derive('Thank you.', presence, None)
        self.assertEqual(vals['voicemail_transcription_state'], 'could_not_ascertain')
        self.assertEqual(vals['voicemail_transcript'], 'Thank you.')
        self.assertEqual(vals['voicemail_speech_presence'], 'could_not_ascertain')
        self.assertEqual(vals['voicemail_speech_reason'], 'weak_voice_activity')
        self.assertEqual(vals['voicemail_speech_confidence'], 0.4)
        empty = sp.derive('', presence, None)
        self.assertEqual(empty['voicemail_transcription_state'], 'could_not_ascertain')
        self.assertEqual(empty['voicemail_transcript'], '')

    def test_no_determination_with_text_is_transcribed_but_not_ascertained(self):
        vals = sp.derive('Thank you.', None, None)
        self.assertEqual(vals['voicemail_transcription_state'], 'transcribed')
        self.assertEqual(vals['voicemail_transcript'], 'Thank you.')
        self.assertEqual(vals['voicemail_speech_presence'], 'could_not_ascertain')
        self.assertEqual(vals['voicemail_speech_reason'], 'route_gave_no_determination')
        self.assertEqual(vals['voicemail_speech_confidence'], 0.0)

    def test_no_determination_with_empty_text_is_could_not_ascertain(self):
        for text in ('', None, '  '):
            vals = sp.derive(text, None, None)
            self.assertEqual(vals['voicemail_transcription_state'], 'could_not_ascertain', repr(text))
            self.assertEqual(vals['voicemail_speech_presence'], 'could_not_ascertain')
            self.assertEqual(vals['voicemail_speech_reason'], 'route_gave_no_determination')

    def test_conflict_is_could_not_ascertain_and_keeps_text(self):
        raw = Raw(Body('x', {'speech_presence': presence_body('speech')}), {PROVIDER: header('no_speech')})
        vals = sp.derive('Call me back.', sp.parse(raw), None)
        self.assertEqual(vals['voicemail_transcription_state'], 'could_not_ascertain')
        self.assertEqual(vals['voicemail_transcript'], 'Call me back.')
        self.assertEqual(vals['voicemail_speech_presence'], 'could_not_ascertain')
        self.assertEqual(vals['voicemail_speech_reason'], 'determination_conflict')
        self.assertEqual(len(vals['voicemail_speech_evidence']['conflict']), 2)

    def test_unreadable_is_treated_as_absent_with_its_own_reason(self):
        raw = Raw(Body('x', {'speech_presence': presence_body(schema='gdo.speech_presence/2')}))
        presence = sp.parse(raw)
        with_text = sp.derive('Hello there.', presence, None)
        self.assertEqual(with_text['voicemail_transcription_state'], 'transcribed')
        self.assertEqual(with_text['voicemail_speech_presence'], 'could_not_ascertain')
        self.assertEqual(with_text['voicemail_speech_reason'], 'determination_unreadable')
        self.assertEqual(with_text['voicemail_speech_evidence']['unreadable_sources'], ['body'])
        empty = sp.derive('', presence, None)
        self.assertEqual(empty['voicemail_transcription_state'], 'could_not_ascertain')
        self.assertEqual(empty['voicemail_speech_reason'], 'determination_unreadable')

    def test_hand_built_presence_is_not_trusted(self):
        forged = {'status': 'ok', 'determination': 'no_speech', 'confidence': 0.9, 'source': 'body'}
        for presence in (forged, dict(forged, source='mystery'), {'status': 'ok'}, {'determination': 'no_speech'},
                         {'status': 'ok', 'determination': 'no_speech', 'confidence': 7, 'source': 'body'},
                         'no_speech', 7, [], {}):
            vals = sp.derive('Hello.', presence, None)
            self.assertNotEqual(vals['voicemail_transcription_state'], 'no_speech', repr(presence))
        self.assertEqual(sp.derive('x', dict(forged, evidence={}), None)['voicemail_transcription_state'],
                         'no_speech')

    def test_no_speech_never_comes_from_text_or_a_missing_determination(self):
        texts = [None, '', ' ', 'Thank you.', 'Thanks for watching!', 'Teksting av Nicolai Winther.',
                 'Fertilisering', 'Storbritannia', 'please subscribe', 'x', 'a' * 5000]
        rng = random.Random(7)
        texts += [''.join(rng.choice('abc .') for _ in range(rng.randint(0, 40))) for _ in range(50)]
        absent = [None, {'status': 'unreadable', 'sources': ['body']},
                  {'status': 'conflict', 'sources': [{'source': 'body', 'determination': 'speech'},
                                                     {'source': 'header', 'determination': 'no_speech'}]}]
        for text in texts:
            for presence in absent:
                for error in (None, '', 'boom'):
                    vals = sp.derive(text, presence, error)
                    self.assertNotEqual(vals['voicemail_transcription_state'], 'no_speech')
                    self.assertNotEqual(vals.get('voicemail_speech_presence'), 'no_speech')

    def test_no_speech_never_keeps_text_in_the_transcript(self):
        for text in (None, '', 'Thank you.', 'a' * 9000):
            vals = sp.derive(text, self.presence('no_speech', 0.9, 'vad_no_speech'), None)
            self.assertEqual(vals['voicemail_transcript'], '')

    def test_only_the_determined_states_carry_a_presence(self):
        for text, presence in (('t', None), ('t', self.presence('speech'))):
            vals = sp.derive(text, presence, 'e')
            self.assertEqual(vals['voicemail_transcription_state'], 'failed')
            self.assertFalse(vals['voicemail_speech_presence'])
            self.assertFalse(vals['voicemail_speech_evidence'])
            self.assertFalse(vals['voicemail_speech_reason'])

    def test_returned_evidence_is_json_serialisable(self):
        for text, presence in (('t', self.presence('speech')), ('t', self.presence('no_speech')), ('t', None)):
            json.dumps(sp.derive(text, presence, None))


class TestContractSamples(unittest.TestCase):
    """The response samples in tests/data/responses, and what Connect makes of each."""

    EXPECT = {
        'speech': ('body', 'transcribed', 'speech', 'speech'),
        'no_speech_digital_silence': ('body', 'no_speech', 'no_speech', 'digital_silence'),
        'no_speech_vad_hiss': ('body', 'no_speech', 'no_speech', 'vad_no_speech'),
        'no_speech_header_only_invented_text': ('provider_header', 'no_speech', 'no_speech', 'vad_no_speech'),
        'could_not_ascertain_weak_voice': ('body', 'could_not_ascertain', 'could_not_ascertain',
                                           'weak_voice_activity'),
        'speech_without_transcript': ('body', 'could_not_ascertain', 'could_not_ascertain',
                                      'speech_without_transcript'),
        'plain_response': (None, 'transcribed', 'could_not_ascertain', 'route_gave_no_determination'),
        'conflict': (None, 'could_not_ascertain', 'could_not_ascertain', 'determination_conflict'),
        'unknown_schema': (None, 'transcribed', 'could_not_ascertain', 'determination_unreadable'),
        'header_x_only_speech': ('header', 'transcribed', 'speech', 'quiet_speech'),
    }

    def load(self, name):
        with open(os.path.join(RESPONSES, name + '.json'), encoding='utf-8') as handle:
            return json.load(handle)

    @staticmethod
    def text_of(body):
        segments = body.get('segments') or []
        joined = '\n'.join(s['text'].strip() for s in segments if s.get('text', '').strip())
        return joined or (body.get('text') or '').strip()

    def test_every_sample_has_an_expectation_and_back(self):
        names = {n[:-5] for n in os.listdir(RESPONSES) if n.endswith('.json')}
        self.assertEqual(names, set(self.EXPECT))

    def test_samples_conform_to_the_schema(self):
        with open(os.path.join(DATA, 'speech_presence.v1.schema.json'), encoding='utf-8') as handle:
            schema = json.load(handle)
        for name in self.EXPECT:
            body = self.load(name)['body']
            if name == 'unknown_schema':
                self.assertTrue(validate(body['speech_presence'], schema))
                continue
            if 'speech_presence' in body:
                errors = validate(body['speech_presence'], schema)
                self.assertEqual(errors, [], '%s: %s' % (name, errors))

    def test_each_sample(self):
        for name, (source, state, determination, reason) in self.EXPECT.items():
            sample = self.load(name)
            body = sample['body']
            raw = Raw(Body(body.get('text', ''), {k: v for k, v in body.items() if k == 'speech_presence'}),
                      sample['headers'])
            parsed = sp.parse(raw)
            if source:
                self.assertEqual(parsed['source'], source, name)
            vals = sp.derive(self.text_of(body), parsed, None)
            self.assertEqual(vals['voicemail_transcription_state'], state, name)
            self.assertEqual(vals['voicemail_speech_presence'], determination, name)
            self.assertEqual(vals['voicemail_speech_reason'], reason, name)
            if state == 'no_speech':
                self.assertEqual(vals['voicemail_transcript'], '', name)

    def test_the_header_agrees_with_the_body_where_both_exist(self):
        for name in ('speech', 'no_speech_digital_silence', 'no_speech_vad_hiss', 'could_not_ascertain_weak_voice',
                     'speech_without_transcript'):
            sample = self.load(name)
            body = sample['body']['speech_presence']
            both = sp.parse(Raw(Body('', {'speech_presence': body}), sample['headers']))
            only_body = sp.parse(Raw(Body('', {'speech_presence': body}), {}))
            only_header = sp.parse(Raw(Body(''), sample['headers']))
            self.assertEqual(both['determination'], only_body['determination'], name)
            self.assertEqual(only_header['determination'], only_body['determination'], name)
            self.assertEqual(only_header['reason'], only_body['reason'], name)


def validate(value, schema, path='$'):
    """The small subset of JSON Schema the sample check needs: no external library."""
    errors = []
    if 'const' in schema and value != schema['const']:
        errors.append('%s: not %r' % (path, schema['const']))
    if 'enum' in schema and value not in schema['enum']:
        errors.append('%s: %r not in enum' % (path, value))
    if 'oneOf' in schema:
        matching = [option for option in schema['oneOf'] if not validate(value, option, path)]
        if len(matching) != 1:
            errors.append('%s: matches %d of the oneOf options' % (path, len(matching)))
    types = schema.get('type')
    if types is not None:
        names = [types] if isinstance(types, str) else types
        mapping = {
            'object': lambda v: isinstance(v, dict), 'array': lambda v: isinstance(v, list),
            'string': lambda v: isinstance(v, str), 'boolean': lambda v: isinstance(v, bool),
            'null': lambda v: v is None, 'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
            'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        }
        if not any(mapping[name](value) for name in names):
            errors.append('%s: %r is not %s' % (path, value, names))
            return errors
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            errors.append('%s: below minimum' % path)
        if 'maximum' in schema and value > schema['maximum']:
            errors.append('%s: above maximum' % path)
    if isinstance(value, str) and 'maxLength' in schema and len(value) > schema['maxLength']:
        errors.append('%s: too long' % path)
    if isinstance(value, dict):
        for key in schema.get('required', []):
            if key not in value:
                errors.append('%s: missing %s' % (path, key))
        props = schema.get('properties', {})
        for key, item in value.items():
            if key in props:
                errors.extend(validate(item, props[key], '%s.%s' % (path, key)))
            elif schema.get('additionalProperties') is False:
                errors.append('%s: unexpected %s' % (path, key))
    if isinstance(value, list) and 'items' in schema:
        for index, item in enumerate(value):
            errors.extend(validate(item, schema['items'], '%s[%d]' % (path, index)))
    return errors


class TestSchemaHelper(unittest.TestCase):
    def test_the_validator_rejects_what_it_should(self):
        with open(os.path.join(DATA, 'speech_presence.v1.schema.json'), encoding='utf-8') as handle:
            schema = json.load(handle)
        good = presence_body()
        self.assertTrue(validate(good, schema), 'a body missing required evidence must fail')
        bad = json.loads(json.dumps(good))
        bad['determination'] = 'maybe'
        self.assertTrue(validate(bad, schema))


if __name__ == '__main__':
    unittest.main()
