# -*- coding: utf-8 -*-
"""Voicemail transcription state and the speech-presence determination.

The transcription route is faked. A fake client returns what the real client
returns from with_raw_response.create: an object with .headers and .parse().
No audio is fetched and no model is called. The pure rules are also covered,
without Odoo, by speech_presence_pure.py.
"""

import importlib.util
import itertools
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.connect.tests.common import ConnectTestCase

PROVIDER = 'llm_provider-x-gdo-speech-presence'
URL = 'https://media.example.com/voicemail/%s.mp3'
LOGGER = 'odoo.addons.connect_enterprise.models.call'
HERE = os.path.dirname(os.path.abspath(__file__))


def presence(det='speech', conf=0.91, reason='speech', **extra):
    return dict({
        'schema': 'gdo.speech_presence/1', 'determination': det, 'confidence': conf, 'reason': reason,
        'rule': 'D2', 'decoded': True, 'text_suppressed': False,
        'evidence': {'audio': {'peak_dbfs': -9.0}, 'vad': {'speech_ms': 3000, 'max_prob': 0.97}},
    }, **extra)


def header(det, conf='0.93', reason='vad_no_speech'):
    return 'v=1;d=%s;c=%s;r=%s;s=0;sm=0;vp=0.07;pk=-52.1;ns=0.97' % (det, conf, reason)


def body(text='', segments=None, speech=None):
    texts = segments if segments is not None else ([text] if text else [])
    return SimpleNamespace(
        text=text, segments=[SimpleNamespace(text=t) for t in texts],
        model_extra={'speech_presence': speech} if speech else {})


def raw(parsed, headers=None):
    return SimpleNamespace(headers=headers or {}, parse=lambda: parsed)


class FakeTranscriptions:
    """audio.transcriptions: only the raw-response path exists, as on the real client."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.with_raw_response = SimpleNamespace(create=self._create)

    def create(self, **kwargs):
        raise AssertionError('voicemail transcription must call with_raw_response.create')

    def _create(self, **kwargs):
        audio = kwargs['file'].read()
        self.calls.append(dict(kwargs, file_bytes=audio))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def client_for(*outcomes):
    transcriptions = FakeTranscriptions(outcomes)
    return SimpleNamespace(audio=SimpleNamespace(transcriptions=transcriptions)), transcriptions


@tagged('post_install', '-at_install')
class TestVoicemailSpeechPresence(ConnectTestCase):

    def setUp(self):
        super().setUp()
        self.counter = itertools.count(1)
        self.client = False
        self.transcriptions = None
        self.api_key = 'configured'
        self.audio_paths = []
        self.audio = b'synthetic-audio'
        settings = type(self.env['connect.settings'])
        original = settings.get_param

        def get_param(settings_self, param, default=False):
            if param == 'openai_api_key':
                return self.api_key
            return original(settings_self, param, default)

        def download(call_self):
            if self.audio is None:
                return None
            handle = tempfile.NamedTemporaryFile(delete=False, suffix='.mp3')
            handle.write(self.audio)
            handle.close()
            self.audio_paths.append(handle.name)
            return handle.name

        patches = (
            patch.object(settings, 'get_param', get_param),
            patch.object(settings, 'get_openai_client', lambda settings_self: self.client),
            patch.object(type(self.env['connect.call']), '_download_voicemail_audio', download),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self._remove_audio)

    def _remove_audio(self):
        for path in self.audio_paths:
            if os.path.exists(path):
                os.remove(path)

    # helpers

    def use_client(self, *outcomes):
        self.client, self.transcriptions = client_for(*outcomes)
        return self.transcriptions

    def new_call(self, url=True, **values):
        """A call, with its queued voicemail transcription already run."""
        if url:
            values['voicemail_url'] = URL % next(self.counter)
        call = self._create_test_call(**values)
        if url and self.api_key:
            call._transcribe_voicemail_job()
        return call

    def plant(self, call, **values):
        """Write columns without the ORM: a record as an earlier release left it."""
        sets = ', '.join('%s = %%s' % column for column in values)
        self.env.flush_all()
        self.env.cr.execute('UPDATE connect_call SET %s WHERE id = %%s' % sets, list(values.values()) + [call.id])
        self.env.invalidate_all()

    # determination and state, one test per contract rule

    def test_body_speech_is_transcribed(self):
        transcriptions = self.use_client(raw(
            body(segments=[' Hi, this is Dana.', ' Please call me back.'], speech=presence('speech', 0.91))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'transcribed')
        self.assertEqual(call.voicemail_transcript, 'Hi, this is Dana.\nPlease call me back.')
        self.assertEqual(call.voicemail_speech_presence, 'speech')
        self.assertEqual(call.voicemail_speech_confidence, 0.91)
        self.assertEqual(call.voicemail_speech_reason, 'speech')
        self.assertEqual(call.voicemail_speech_evidence['source'], 'body')
        self.assertEqual(call.voicemail_speech_evidence['vad']['speech_ms'], 3000)
        self.assertFalse(call.voicemail_transcription_error)
        self.assertTrue(call.voicemail_transcription_date)
        self.assertEqual(call.voicemail_transcription_route, transcriptions.calls[0]['model'])
        self.assertTrue(call.voicemail_transcription_route)

    def test_the_request_is_the_plain_request(self):
        transcriptions = self.use_client(raw(body('Hello.', speech=presence())))
        self.new_call()
        self.assertEqual(len(transcriptions.calls), 1)
        sent = transcriptions.calls[0]
        self.assertEqual(sent['response_format'], 'verbose_json')
        self.assertEqual(sent['timestamp_granularities'], ['segment'])
        self.assertEqual(sent['file_bytes'], b'synthetic-audio')
        for name in ('extra_body', 'language', 'prompt', 'temperature', 'extra_headers'):
            self.assertNotIn(name, sent)
        for path in self.audio_paths:
            self.assertFalse(os.path.exists(path), 'the temporary audio file is removed')

    def test_header_only_no_speech_drops_the_invented_text(self):
        self.use_client(raw(
            body(' Teksting av Nicolai Winther.', speech=None), {PROVIDER: header('no_speech')}))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'no_speech')
        self.assertEqual(call.voicemail_transcript, '')
        self.assertEqual(call.voicemail_speech_presence, 'no_speech')
        self.assertEqual(call.voicemail_speech_reason, 'vad_no_speech')
        self.assertEqual(call.voicemail_speech_evidence['source'], 'provider_header')
        self.assertEqual(
            call.voicemail_speech_evidence['connect_suppressed_text'], 'Teksting av Nicolai Winther.')

    def test_body_no_speech_with_text_the_server_did_not_suppress(self):
        self.use_client(raw(body('Thank you.', speech=presence('no_speech', 0.9, 'vad_no_speech'))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'no_speech')
        self.assertEqual(call.voicemail_transcript, '')
        self.assertEqual(call.voicemail_speech_evidence['connect_suppressed_text'], 'Thank you.')

    def test_body_no_speech_with_text_the_server_did_suppress(self):
        self.use_client(raw(body('', speech=presence('no_speech', 0.99, 'digital_silence', text_suppressed=True))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'no_speech')
        self.assertEqual(call.voicemail_transcript, '')
        self.assertEqual(call.voicemail_speech_evidence['connect_suppressed_text'], '')

    def test_no_determination_with_a_filler_phrase_is_never_no_speech(self):
        self.use_client(raw(body('Thank you.')))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'transcribed')
        self.assertEqual(call.voicemail_transcript, 'Thank you.')
        self.assertEqual(call.voicemail_speech_presence, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_reason, 'route_gave_no_determination')
        self.assertNotEqual(call.voicemail_transcription_state, 'no_speech')

    def test_no_determination_with_empty_text_is_could_not_ascertain(self):
        self.use_client(raw(body('')))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_presence, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_reason, 'route_gave_no_determination')
        self.assertFalse(call.voicemail_transcript)

    def test_speech_with_empty_text_is_could_not_ascertain(self):
        self.use_client(raw(body('', speech=presence('speech', 0.9))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_presence, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_reason, 'speech_without_transcript')

    def test_server_could_not_ascertain_keeps_the_text(self):
        self.use_client(raw(body(
            'Thank you.', speech=presence('could_not_ascertain', 0.4, 'weak_voice_activity'))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'could_not_ascertain')
        self.assertEqual(call.voicemail_transcript, 'Thank you.')
        self.assertEqual(call.voicemail_speech_reason, 'weak_voice_activity')
        self.assertEqual(call.voicemail_speech_confidence, 0.4)

    def test_body_and_header_that_disagree_are_a_conflict(self):
        self.use_client(raw(
            body('Call me back.', speech=presence('speech')), {PROVIDER: header('no_speech')}))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_presence, 'could_not_ascertain')
        self.assertEqual(call.voicemail_speech_reason, 'determination_conflict')
        self.assertEqual(call.voicemail_transcript, 'Call me back.')

    def test_an_unknown_schema_is_unreadable_and_treated_as_absent(self):
        self.use_client(raw(body('Hello.', speech=presence(schema='gdo.speech_presence/2'))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'transcribed')
        self.assertEqual(call.voicemail_speech_reason, 'determination_unreadable')

    def test_a_plain_response_never_gives_no_speech(self):
        for text in ('', 'Thank you.', 'Thanks for watching!', 'Teksting av Nicolai Winther.', 'Hello there.'):
            with self.subTest(text=text):
                self.use_client(raw(body(text)))
                call = self.new_call()
                self.assertNotEqual(call.voicemail_transcription_state, 'no_speech')
                self.assertNotEqual(call.voicemail_speech_presence, 'no_speech')

    def test_no_speech_never_leaves_text_in_the_transcript(self):
        self.use_client(raw(body('Thank you.', speech=presence('no_speech', 0.9, 'vad_no_speech'))))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'no_speech')
        self.assertEqual(call.voicemail_transcript, '')
        self.use_client(raw(body('A real message.', speech=presence('speech'))))
        call.transcribe_voicemail()
        self.assertEqual(call.voicemail_transcription_state, 'transcribed')
        self.use_client(raw(body('Thank you.', speech=presence('no_speech', 0.9, 'vad_no_speech'))))
        call.transcribe_voicemail()
        self.assertEqual(call.voicemail_transcription_state, 'no_speech')
        self.assertEqual(call.voicemail_transcript, '', 'an earlier transcript does not survive a no_speech result')

    # queueing and failure

    def test_a_new_voicemail_waits_for_its_queued_transcription(self):
        transcriptions = self.use_client(raw(body('Hello.', speech=presence())))
        call = self.new_call(url=False)
        call.write({'voicemail_url': URL % 'queued'})
        self.assertEqual(call.voicemail_transcription_state, 'pending')
        self.assertEqual(transcriptions.calls, [])
        jobs = self.env['queue.job'].sudo().search(
            [('method_name', '=', '_transcribe_voicemail_job')])
        self.assertIn(call, jobs.mapped('records'))

    def test_a_replaced_voicemail_drops_the_outcome_of_the_one_before(self):
        self.use_client(raw(body('Hello.', speech=presence())))
        call = self.new_call()
        call.write({'voicemail_url': URL % 'replacement'})
        self.assertEqual(call.voicemail_transcription_state, 'pending')
        self.assertFalse(call.voicemail_speech_presence)
        self.assertFalse(call.voicemail_speech_evidence)
        self.assertFalse(call.voicemail_transcript)

    def test_no_key_leaves_the_voicemail_without_a_state(self):
        self.api_key = False
        call = self.new_call()
        self.assertFalse(call.voicemail_transcription_state)

    def test_a_missing_client_is_failed_with_its_reason(self):
        self.client = False
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'failed')
        self.assertEqual(call.voicemail_transcription_error, 'OpenAI client not configured')

    def test_audio_not_available_is_failed(self):
        self.use_client(raw(body('Hello.')))
        self.audio = None
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'failed')
        self.assertEqual(call.voicemail_transcription_error, 'Voicemail audio not available')
        self.assertEqual(self.transcriptions.calls, [])

    # the write that starts it all

    def test_a_write_that_clears_the_url_does_not_transcribe(self):
        transcriptions = self.use_client(raw(body('Hello.', speech=presence())))
        call = self.new_call(url=False)
        call.write({'voicemail_url': False})
        self.assertEqual(transcriptions.calls, [])
        self.assertFalse(call.voicemail_transcription_state)

    # summary

    def test_the_summary_runs_only_for_a_transcribed_voicemail(self):
        summarize = patch.object(
            type(self.env['connect.recording']), 'make_summary', return_value={'summary': 'A short summary.'})
        outcomes = (
            (raw(body('Call me back.', speech=presence())), 'transcribed', True),
            (raw(body('Thank you.', speech=presence('no_speech', 0.9, 'vad_no_speech'))), 'no_speech', False),
            (raw(body('Thank you.', speech=presence('could_not_ascertain', 0.4, 'weak_voice_activity'))),
             'could_not_ascertain', False),
            (raw(body('')), 'could_not_ascertain', False),
            (RuntimeError('boom'), 'failed', False),
        )
        for outcome, state, summarised in outcomes:
            with self.subTest(state=state), summarize as make_summary, mute_logger(LOGGER):
                self.use_client(outcome)
                self.api_key = 'configured'
                call = self.new_call(url=False)
                self.plant(call, voicemail_url=URL % call.id)
                call.action_transcribe()
                call._transcribe_voicemail_job()
                self.assertEqual(call.voicemail_transcription_state, state)
                self.assertEqual(make_summary.called, summarised)
                if summarised:
                    self.assertIn('A short summary.', call.summary)
                else:
                    self.assertFalse(call.summary)

    def test_summarize_voicemail_itself_refuses_a_voicemail_that_is_not_transcribed(self):
        self.use_client(raw(body('x')))
        call = self.new_call(url=False)
        call.write({'voicemail_transcript': 'Leftover text.', 'voicemail_transcription_state': 'no_speech'})
        with patch.object(type(self.env['connect.recording']), 'make_summary') as make_summary:
            call._summarize_voicemail()
        make_summary.assert_not_called()

    def test_a_voicemail_without_a_recording_fills_the_prompt_from_its_call(self):
        settings = self.env['connect.settings'].sudo()
        settings.set_param('card_guard', True)
        settings.set_param('summary_prompt', 'The {direction} call from {caller_name}: {transcript}')
        call = self.new_call(url=False)
        self.plant(call, direction='incoming', caller='+15550100001')
        call.write({'voicemail_transcript': 'My card is 4111 1111 1111 1111.',
                    'voicemail_transcription_state': 'transcribed'})
        client = MagicMock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Short.'))], usage=None)
        with patch.object(type(settings), 'get_openai_client', return_value=client):
            call._summarize_voicemail()
        [message] = client.chat.completions.create.call_args.kwargs['messages']
        self.assertIn('The incoming call from +15550100001: My card is', message['content'])
        self.assertNotIn('4111', message['content'])
        self.assertIn('Short.', call.summary)

    def test_the_auto_path_does_not_summarize(self):
        self.use_client(raw(body('Call me back.', speech=presence())))
        with patch.object(type(self.env['connect.recording']), 'make_summary') as make_summary:
            self.new_call()
        make_summary.assert_not_called()

    # fields, migration, views

    def test_the_new_fields_are_readonly_and_not_copied(self):
        names = (
            'voicemail_transcription_state', 'voicemail_speech_presence', 'voicemail_speech_confidence',
            'voicemail_speech_reason', 'voicemail_speech_evidence',
            'voicemail_transcription_date', 'voicemail_transcription_route')
        fields_ = self.env['connect.call']._fields
        for name in names:
            self.assertTrue(fields_[name].readonly, name)
            self.assertFalse(fields_[name].copy, name)
        self.assertEqual(
            [key for key, _label in fields_['voicemail_transcription_state'].selection],
            ['pending', 'transcribed', 'no_speech', 'could_not_ascertain', 'failed'])
        self.assertEqual(
            [key for key, _label in fields_['voicemail_speech_presence'].selection],
            ['speech', 'no_speech', 'could_not_ascertain'])
        labels = dict(fields_['voicemail_transcription_state'].selection)
        self.assertEqual(labels['pending'], 'Waiting for transcription')
        self.assertEqual(labels['no_speech'], 'No speech')
        self.assertEqual(labels['could_not_ascertain'], 'Needs listening')

    def test_a_copy_does_not_carry_the_transcription_state(self):
        self.use_client(raw(body('Hello.', speech=presence())))
        call = self.new_call()
        self.assertEqual(call.voicemail_transcription_state, 'transcribed')
        data = call.copy_data()[0]
        for name in ('voicemail_transcription_state', 'voicemail_speech_presence', 'voicemail_speech_confidence',
                     'voicemail_speech_reason', 'voicemail_speech_evidence',
                     'voicemail_transcription_date', 'voicemail_transcription_route'):
            self.assertNotIn(name, data)

    def test_the_migration_backfills_facts_only(self):
        path = os.path.join(HERE, '..', 'migrations', '19.0.1.4.0', 'post-migration.py')
        spec = importlib.util.spec_from_file_location('connect_enterprise_voicemail_migration', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        errored = self._create_test_call(voicemail_transcription_error='Error code: 429')
        transcribed = self._create_test_call(voicemail_transcript='Call me back.')
        both = self._create_test_call(voicemail_transcript='Earlier text.', voicemail_transcription_error='timeout')
        neither = self._create_test_call()
        blank = self._create_test_call(voicemail_transcript='   ', voicemail_transcription_error='')
        migration.migrate(self.env.cr, '19.0.1.3.1')
        self.env.invalidate_all()
        self.assertEqual(errored.voicemail_transcription_state, 'failed')
        self.assertEqual(transcribed.voicemail_transcription_state, 'transcribed')
        self.assertEqual(both.voicemail_transcription_state, 'failed')
        self.assertFalse(neither.voicemail_transcription_state)
        self.assertFalse(blank.voicemail_transcription_state)
        self.assertFalse(transcribed.voicemail_speech_presence, 'the migration never invents a determination')
        self.assertEqual(self.env['connect.call'].search_count(
            [('voicemail_transcription_state', 'in', ['pending', 'no_speech'])]), 0)
        self.assertEqual(self.env['connect.call'].search_count(
            [('voicemail_speech_presence', '=', 'no_speech')]), 0)
        migration.migrate(self.env.cr, '19.0.1.3.1')
        self.env.invalidate_all()
        self.assertEqual(errored.voicemail_transcription_state, 'failed', 'running it again changes nothing')

    def test_the_migration_leaves_a_decided_state_alone(self):
        path = os.path.join(HERE, '..', 'migrations', '19.0.1.4.0', 'post-migration.py')
        spec = importlib.util.spec_from_file_location('connect_enterprise_voicemail_migration_again', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        call = self._create_test_call(voicemail_transcript='Text.')
        call.write({'voicemail_transcription_state': 'could_not_ascertain'})
        migration.migrate(self.env.cr, '19.0.1.3.1')
        self.env.invalidate_all()
        self.assertEqual(call.voicemail_transcription_state, 'could_not_ascertain')

@tagged('post_install', '-at_install')
class TestVoicemailTranscriptionViews(ConnectTestCase):
    """The badge, the debug-only evidence, the list column and the filters."""

    def _arch(self, xmlid):
        """The view with every extension applied. It also has to post-process cleanly."""
        view = self.env.ref(xmlid)
        self.env[view.model].get_view(view.id, view.type)
        return view._get_combined_arch()

    def test_the_call_form_shows_one_badge_and_keeps_the_evidence_for_debug(self):
        arch = self._arch('connect.view_connect_call_form')
        badge = arch.xpath("//field[@name='voicemail_transcription_state']")
        self.assertEqual(len(badge), 1)
        self.assertEqual(badge[0].get('widget'), 'badge')
        # The badge sits in the voicemail group, next to the player, so it is absent until there is audio.
        self.assertEqual(len(badge[0].getparent().xpath("./field[@name='voicemail_widget']")), 1)
        for name in ('voicemail_speech_presence', 'voicemail_speech_confidence', 'voicemail_speech_reason',
                     'voicemail_speech_evidence',
                     'voicemail_transcription_route', 'voicemail_transcription_date'):
            found = arch.xpath("//field[@name='%s']" % name)
            self.assertEqual(len(found), 1, name)
            holders = [a for a in found[0].iterancestors() if a.get('groups') == 'base.group_no_one']
            self.assertTrue(holders, '%s is for debug mode only' % name)
        transcript = arch.xpath("//field[@name='voicemail_transcript']")[0]
        self.assertIn('not voicemail_transcript', transcript.get('invisible', ''))
        error = arch.xpath("//field[@name='voicemail_transcription_error']")[0]
        self.assertIn('not voicemail_transcription_error', error.get('invisible', ''))

    def test_the_voicemail_box_form_shows_the_badge(self):
        arch = self._arch('connect_pbx.voicemail_form')
        self.assertEqual(len(arch.xpath("//field[@name='voicemail_transcription_state'][@widget='badge']")), 1)
        self.assertEqual(len(arch.xpath("//field[@name='voicemail_speech_evidence']")), 1)

    def test_lists_and_searches_offer_the_state(self):
        for xmlid in ('connect.view_connect_call_tree', 'connect_pbx.voicemail_list'):
            arch = self._arch(xmlid)
            column = arch.xpath("//field[@name='voicemail_transcription_state']")
            self.assertEqual(len(column), 1, xmlid)
            self.assertIn(column[0].get('optional'), ('show', 'hide'), xmlid)
        for xmlid in ('connect.connect_call_search', 'connect_pbx.voicemail_search'):
            arch = self._arch(xmlid)
            names = {f.get('name'): f.get('domain') or f.get('context') for f in arch.xpath('//filter')}
            for name in ('no_speech', 'needs_listening', 'waiting_transcription', 'transcription_failed',
                         'by_transcription_state'):
                self.assertIn(name, names, '%s: %s' % (xmlid, name))
            self.assertIn('could_not_ascertain', names['needs_listening'])
            self.assertIn('failed', names['needs_listening'])
            self.assertIn('voicemail_transcription_state', names['by_transcription_state'])

    def test_the_filters_find_the_right_records(self):
        calls = self.env['connect.call']
        states = ['no_speech', 'could_not_ascertain', 'failed', 'pending', 'transcribed']
        made = {}
        for state in states:
            made[state] = self._create_test_call()
            made[state].write({'voicemail_transcription_state': state})
        arch = self._arch('connect_pbx.voicemail_search')
        domains = {f.get('name'): f.get('domain') for f in arch.xpath('//filter[@domain]')}
        mine = calls.browse([c.id for c in made.values()])
        from odoo.tools.safe_eval import safe_eval
        picked = {
            name: set(mine.filtered_domain(safe_eval(domains[name])).mapped('voicemail_transcription_state'))
            for name in ('no_speech', 'needs_listening', 'waiting_transcription', 'transcription_failed')}
        self.assertEqual(picked['no_speech'], {'no_speech'})
        self.assertEqual(picked['needs_listening'], {'could_not_ascertain', 'failed'})
        self.assertEqual(picked['waiting_transcription'], {'pending'})
        self.assertEqual(picked['transcription_failed'], {'failed'})
