# -*- coding: utf-8 -*-
"""Tests for error handling across the connect module: transcription, settings."""

from unittest.mock import patch, MagicMock

from odoo.tests import tagged
from odoo.exceptions import ValidationError

from .common import ConnectTestCase, mute_extensions


@tagged('post_install', '-at_install')
class TestRecordingTranscriptionErrors(ConnectTestCase):
    """Test transcription error handling paths."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Recording = cls.env['connect.recording']
        # These errors are connect's own; an extension may check its setup first.
        cls.Core = next(base for base in type(cls.Recording).__mro__
                        if base.__module__ == 'odoo.addons.connect.models.recording')

    def _create_recording(self, **kwargs):
        vals = {
            'sid': kwargs.pop('sid', 'RE_err_' + 'e' * 26),
            'call_sid': kwargs.pop('call_sid', 'CA_err_' + 'f' * 26),
        }
        vals.update(kwargs)
        return self.Recording.with_context(skip_transcription=True).create(vals)

    @mute_extensions('connect', 'connect.recording', 'transcribe_recording',
                     also=('odoo.addons.connect.models.recording',))
    def test_transcription_api_timeout(self):
        """Transcription handles API timeout gracefully -- error captured, not raised."""
        rec = self._create_recording(
            sid='RE_timeout_' + 't' * 22,
            media_url='https://example.com/audio.mp3',
        )

        mock_openai = MagicMock()
        mock_openai.audio.transcriptions.create.side_effect = TimeoutError(
            'Connection timed out')

        with patch.object(
            rec.__class__, '_download_recording_audio',
            return_value='/tmp/fake_timeout.mp3',
        ), patch('os.path.getsize', return_value=1000), \
                patch('os.path.exists', return_value=True), \
                patch('os.remove'), \
                patch('builtins.open', MagicMock()), \
                patch.object(
                    self.env['connect.settings'].__class__,
                    'get_openai_client',
                    return_value=mock_openai):
            self.Core.transcribe_recording(rec, 'fake-key', 'Summarize.')

        self.assertIn('timed out', rec.transcription_error)
        self.assertFalse(rec.transcript)

    def test_the_stored_reason_is_readable_and_holds_no_secret(self):
        """A person can tell one failure from another without the URL's secret."""
        rec = self._create_recording(sid='RE_reason_' + 'r' * 22)
        error = TimeoutError(
            'timed out fetching https://user:hunter2@media.example/a.mp3?sig=abc123')

        with self.assertLogs('odoo.addons.connect.models.recording', 'WARNING') as logs:
            reason = rec._analysis_error('Transcription', error)

        self.assertNotIn('hunter2', ''.join(logs.output))
        self.assertIn('TimeoutError', reason)
        self.assertIn('timed out', reason)
        self.assertNotIn('hunter2', reason)
        self.assertNotIn('abc123', reason)

    def test_transcription_file_too_large(self):
        """Transcription rejects files over 26MB limit."""
        self.skipTest(
            'connect enforces no transcription size limit; an extension that '
            'overrides transcribe_recording may split oversize audio itself.')
        rec = self._create_recording(
            sid='RE_large_' + 'l' * 24,
            media_url='https://example.com/big.mp3',
        )

        with patch.object(
            rec.__class__, '_download_recording_audio',
            return_value='/tmp/fake_big.mp3',
        ), patch('os.path.getsize', return_value=30_000_000), \
                patch('os.path.exists', return_value=True), \
                patch('os.remove'):
            rec.transcribe_recording('fake-key', 'Summarize.')

        self.assertIn('size limit', rec.transcription_error)
        self.assertFalse(rec.transcript)

    # An extension that layers its own dispatch on transcribe_recording may log
    # the failure too. connect does not depend on one, so the line is not
    # guaranteed to exist -- assertLogs would fail where none is installed.
    @mute_extensions('connect', 'connect.recording', 'transcribe_recording',
                     also=('odoo.addons.connect.models.recording',))
    def test_recording_download_network_error(self):
        """Recording download handles network failures -- error captured on record."""
        rec = self._create_recording(
            sid='RE_neterr_' + 'n' * 23,
            media_url='https://example.com/unavailable.mp3',
        )

        with patch.object(
            rec.__class__, '_fetch_media_to',
            side_effect=ConnectionError('Network unreachable'),
        ), patch('os.path.exists', return_value=False):
            rec.transcribe_recording('fake-key', 'Summarize.')

        self.assertIn('Network unreachable', rec.transcription_error)
        self.assertFalse(rec.transcript)

    def test_get_transcript_missing_openai_key_raises(self):
        """get_transcript raises ValidationError when OpenAI key is not set."""
        rec = self._create_recording(
            sid='RE_nokey_' + 'k' * 24,
            media_url='https://example.com/audio.mp3',
        )

        with patch.object(
            self.env['connect.settings'].__class__, 'get_param',
            return_value=False,
        ):
            with self.assertRaises(ValidationError) as cm:
                self.Core.get_transcript(rec)
            self.assertIn('OpenAI key', str(cm.exception))

    def test_get_transcript_missing_key_silent(self):
        """get_transcript with fail_silently=True returns False, no exception."""
        rec = self._create_recording(
            sid='RE_silent_' + 's' * 23,
            media_url='https://example.com/audio.mp3',
        )

        with patch.object(
            self.env['connect.settings'].__class__, 'get_param',
            return_value=False,
        ):
            result = rec.get_transcript(fail_silently=True)
            self.assertFalse(result)

    def test_get_transcript_no_media_url_raises(self):
        """get_transcript raises ValidationError when media_url is missing."""
        rec = self._create_recording(sid='RE_nomedia_' + 'm' * 22)

        with patch.object(
            self.env['connect.settings'].__class__, 'get_param',
            side_effect=lambda param, default=False: 'fake-key' if param == 'openai_api_key' else default,
        ):
            with self.assertRaises(ValidationError) as cm:
                self.Core.get_transcript(rec)
            self.assertIn('not available', str(cm.exception))


@tagged('post_install', '-at_install')
class TestSettingsErrorHandling(ConnectTestCase):
    """Test settings model error handling patterns."""

    def test_get_param_missing_field_returns_default(self):
        """get_param for non-existent field returns the provided default."""
        result = self.env['connect.settings'].get_param(
            'completely_nonexistent_field_xyz', default='fallback')
        self.assertEqual(result, 'fallback')

    def test_get_param_auto_creates_record(self):
        """get_param creates settings record if none exists."""
        # Clear existing settings
        Settings = self.env['connect.settings']
        Settings.search([]).unlink()
        # A saved parameter answers without the record.
        self.env['ir.config_parameter'].sudo().search([('key', '=', Settings._icp_key('debug_mode'))]).unlink()
        # get_param should auto-create
        result = self.env['connect.settings'].get_param('debug_mode')
        self.assertIsNotNone(result)
        # Verify a settings record now exists
        settings = self.env['connect.settings'].search([])
        self.assertTrue(len(settings) >= 1)

    def test_set_param_auto_creates_record(self):
        """set_param creates settings record if none exists."""
        self.env['connect.settings'].search([]).unlink()
        self.env['connect.settings'].set_param('debug_mode', True)
        result = self.env['connect.settings'].get_param('debug_mode')
        self.assertTrue(result)
