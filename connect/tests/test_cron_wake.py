# -*- coding: utf-8 -*-
"""Connect crons run when their work arrives."""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from ..tools.cron import wake_cron
from .common_contact import ContactCommon


class CronWakeCase(TransactionCase):

    def _cron(self, xmlid):
        cron = self.env.ref(xmlid).sudo()
        cron.active = True
        return cron

    def _triggers(self, xmlid):
        return self.env['ir.cron.trigger'].sudo().search(
            [('cron_id', '=', self._cron(xmlid).id)], order='id')

    def _new_triggers(self, xmlid, before):
        return self._triggers(xmlid) - before


@tagged('post_install', '-at_install')
class TestCronWake(CronWakeCase):

    def test_wake_schedules_now_or_at_a_time(self):
        xmlid = 'connect.cron_redact_recordings'
        before = self._triggers(xmlid)
        later = fields.Datetime.now() + timedelta(hours=1)
        wake_cron(self.env, xmlid)
        wake_cron(self.env, xmlid, later)
        new = self._new_triggers(xmlid, before)
        self.assertEqual(len(new), 2)
        self.assertEqual(new[1].call_at, later)

    def test_wake_of_an_unknown_cron_does_nothing(self):
        wake_cron(self.env, 'connect.no_such_cron')


@tagged('post_install', '-at_install')
class TestContactSealWake(ContactCommon, CronWakeCase):

    def test_a_written_decision_wakes_the_seal_cron(self):
        xmlid = 'connect.cron_contact_seal_ledger'
        before = self._triggers(xmlid)
        self.gate._decide(self.request())
        self.assertTrue(self._new_triggers(xmlid, before))


@tagged('post_install', '-at_install')
class TestRecordingWake(CronWakeCase):

    def _recording(self, **values):
        values.setdefault('status', 'completed')
        return self.env['connect.recording'].with_context(skip_transcription=True).create(values)

    def test_a_queued_transcription_wakes_the_cron(self):
        xmlid = 'connect.cron_transcribe_recordings'
        before = self._triggers(xmlid)
        self._recording(transcription_pending=True)
        self.assertTrue(self._new_triggers(xmlid, before))

    def test_a_transcription_retry_wakes_the_cron_at_its_time(self):
        xmlid = 'connect.cron_transcribe_recordings'
        recording = self._recording()
        before = self._triggers(xmlid)
        retry_at = fields.Datetime.now() + timedelta(hours=1)
        recording.write({'transcription_pending': True, 'transcription_retry_at': retry_at})
        self.assertEqual(self._new_triggers(xmlid, before).mapped('call_at'), [retry_at])

    def test_a_failed_silencing_wakes_the_cron_after_the_backoff(self):
        xmlid = 'connect.cron_redact_recordings'
        recording = self._recording()
        before = self._triggers(xmlid)
        recording._redaction_failed('No audio to silence yet')
        self.assertEqual(
            self._new_triggers(xmlid, before).mapped('call_at'), [recording.redaction_next_at])

    def test_silencing_cut_short_by_the_time_budget_wakes_the_cron(self):
        xmlid = 'connect.cron_redact_recordings'
        recordings = self._recording() + self._recording()
        recordings.with_context(recording_redaction=True).write(
            {'redaction_state': 'pending', 'redaction_next_at': False})
        before = self._triggers(xmlid)
        with patch.object(type(recordings), '_redact_stored_audio', autospec=True), \
                patch.object(type(self.env['ir.cron']), '_commit_progress',
                             autospec=True, return_value=0.0):
            self.env['connect.recording']._cron_redact_recordings()
        self.assertTrue(self._new_triggers(xmlid, before))


@tagged('post_install', '-at_install')
class TestCarrierCopyWake(CronWakeCase):

    def test_queued_copies_wake_their_carrier_cron(self):
        recording = self.env['connect.recording'].with_context(skip_transcription=True).create(
            {'status': 'completed'})
        media = self.env['connect.message.media']
        for records in (recording, media):
            xmlid = records._carrier_cron
            before = self._triggers(xmlid)
            records._enqueue_carrier_copy()
            self.assertTrue(self._new_triggers(xmlid, before))
