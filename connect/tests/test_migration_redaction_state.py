# -*- coding: utf-8 -*-
"""Recordings the old gate watched become pending, and its held carrier deletes are released."""
import importlib.util
from pathlib import Path

from odoo import fields
from odoo.tests import TransactionCase, tagged


def _migration():
    path = Path(__file__).parents[1] / 'migrations' / '19.0.4.8.2' / 'post-migrate.py'
    spec = importlib.util.spec_from_file_location('connect_redaction_state_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestRedactionStateMigration(TransactionCase):

    def _call(self):
        return self.env['connect.call'].create({
            'direction': 'incoming', 'status': 'completed',
            'caller': '+15551234567', 'called': '+15559876543'})

    def _recording(self, call):
        return self.env['connect.recording'].with_context(skip_transcription=True).create({
            'call': call.id, 'status': 'completed', 'duration': 8})

    def _mark(self, call, kind):
        self.env['connect.recording.mark'].with_context(
            recording_redaction=True).create({
                'call': call.id, 'kind': kind, 'occurred_at': fields.Datetime.now()})

    def _reset(self, recording):
        self.env.flush_all()
        self.env.cr.execute("""
            UPDATE connect_recording
               SET redaction_state = 'none', redaction_pending_since = NULL,
                   redaction_next_at = NULL
             WHERE id = %s
        """, [recording.id])
        recording.invalidate_recordset()

    def test_recordings_on_marked_calls_become_pending_and_the_rest_stay(self):
        marked_call, plain_call, resumed_call = self._call(), self._call(), self._call()
        marked = self._recording(marked_call)
        plain = self._recording(plain_call)
        resumed = self._recording(resumed_call)
        self._mark(marked_call, 'pause')
        self._mark(resumed_call, 'resume')
        for recording in (marked, plain, resumed):
            self._reset(recording)
        _migration().migrate(self.env.cr, '19.0.4.7.8')
        self.env.invalidate_all()
        self.assertEqual(marked.redaction_state, 'pending')
        self.assertTrue(marked.redaction_pending_since)
        self.assertTrue(marked.redaction_next_at)
        self.assertEqual(plain.redaction_state, 'none')
        self.assertEqual(resumed.redaction_state, 'none')
        _migration().migrate(self.env.cr, '19.0.4.7.8')
        self.env.invalidate_all()
        self.assertEqual(marked.redaction_state, 'pending')
        self.assertEqual(plain.redaction_state, 'none')

    def test_carrier_deletes_held_by_the_old_gate_are_released(self):
        call = self._call()
        recording = self._recording(call)
        self.env.flush_all()
        self.env.cr.execute("""
            UPDATE connect_recording
               SET provider_delete_pending = false, provider_delete_attempts = 5,
                   provider_delete_error = 'Pause and stop marks are not yet silenced on the kept copy.'
             WHERE id = %s
        """, [recording.id])
        other = self._recording(self._call())
        self.env.flush_all()
        self.env.cr.execute("""
            UPDATE connect_recording
               SET provider_delete_attempts = 2, provider_delete_error = 'carrier unreachable'
             WHERE id = %s
        """, [other.id])
        self.env.flush_all()
        self.env.invalidate_all()
        _migration().migrate(self.env.cr, '19.0.4.7.8')
        self.env.invalidate_all()
        self.assertEqual(recording.provider_delete_attempts, 0)
        self.assertFalse(recording.provider_delete_error)
        self.assertFalse(recording.provider_delete_pending)
        self.assertEqual(other.provider_delete_attempts, 2)
        self.assertEqual(other.provider_delete_error, 'carrier unreachable')
