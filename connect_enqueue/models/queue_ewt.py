# -*- coding: utf-8 -*-
"""connect.queue — EWT (Estimated Wait Time) computation.

EWT formula::

    ewt = (avg time-to-assign over last 30 minutes) * pending_ahead / agents_ready

Fallback to ``ewt_default_seconds`` when the recent sample size < 5
(low-traffic volatility guard).

Cron cadence: 1 minute. The ``ewt_stale_threshold_seconds`` field flags
reads older than the cron cadence so the IVR knows not to publish a
stale value.
"""

import logging
from datetime import timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


_HEARTBEAT_EWT = 'connect_enqueue.ewt_cron_last_run'
_EWT_SAMPLE_WINDOW_MINUTES = 30
_EWT_MIN_SAMPLE_SIZE = 5  # minimum sample; below this, use ewt_default_seconds


class ConnectQueueEwt(models.Model):
    _inherit = 'connect.queue'

    def compute_ewt(self):
        """Pure compute (no write). Returns int seconds.

        Formula: ewt = avg_ttl * max(1, pending_ahead) / max(1, agents_ready).
        Divides by agents_ready so a queue with 5 ready agents doesn't
        overstate by 5x. Result clamped to ``queue.max_wait_time`` to
        avoid publishing multi-hour ETAs from outlier samples.

        Public method so the IVR controller can also call it directly
        when a stale read is unacceptable. The cron writes the value
        back so subsequent reads are O(1).
        """
        self.ensure_one()
        Task = self.env['connect.task'].sudo()
        cutoff = fields.Datetime.now() - timedelta(
            minutes=_EWT_SAMPLE_WINDOW_MINUTES)
        recent = Task.search([
            ('queue_id', '=', self.id),
            ('state', 'in', ('completed', 'assigned')),
            ('assigned_at', '>=', cutoff),
            ('assigned_at', '!=', False),
        ])
        if len(recent) < _EWT_MIN_SAMPLE_SIZE:
            _logger.debug(
                '[ewt] event=ewt_fallback queue_id=%s sample=%s '
                'fallback=%s', self.id, len(recent),
                self.ewt_default_seconds)
            return int(self.ewt_default_seconds or 0)
        # Average time-to-assign across the recent set.
        total_seconds = 0.0
        n = 0
        for t in recent:
            if t.assigned_at and t.entered_at:
                total_seconds += (
                    t.assigned_at - t.entered_at).total_seconds()
                n += 1
        if n == 0:
            return int(self.ewt_default_seconds or 0)
        avg = total_seconds / n
        pending_ahead = Task.search_count([
            ('queue_id', '=', self.id),
            ('state', '=', 'pending'),
        ])
        # Agent-parallelism factor. Counts agents currently in a
        # can_be_assigned activity AND assigned to this queue.
        agents_ready = self.env['connect.agent.queue'].sudo().search_count([
            ('queue_id', '=', self.id),
            ('enabled', '=', True),
            ('agent_id.activity_id.can_be_assigned', '=', True),
        ])
        denom = max(1, agents_ready)
        numer = max(1, pending_ahead)
        ewt = int(avg * numer / denom)
        # Upper clamp — never publish > max_wait_time.
        cap = self.max_wait_time or 3600
        if ewt > cap:
            ewt = cap
        _logger.debug(
            '[ewt] event=ewt queue_id=%s ewt_seconds=%s recent_count=%s '
            'pending_ahead=%s agents_ready=%s',
            self.id, ewt, n, pending_ahead, agents_ready)
        return ewt

    def is_ewt_stale(self):
        """True if ``ewt_seconds_at`` is older than the staleness window."""
        self.ensure_one()
        if not self.ewt_seconds_at:
            return True
        threshold = self.ewt_stale_threshold_seconds or 240
        age = (fields.Datetime.now() - self.ewt_seconds_at).total_seconds()
        return age > threshold

    @api.model
    def _cron_compute_queue_ewt(self):
        """Cron entry — recompute ``ewt_seconds`` for every active queue.

        DB write only when value changes. Aggregate INFO once per tick.
        Writes a heartbeat ir.config_parameter for the health check.
        """
        now = fields.Datetime.now()
        queues = self.sudo().search([])
        recomputed = 0
        unchanged = 0
        stale_warnings = 0
        for q in queues:
            try:
                new_ewt = q.compute_ewt()
            except Exception:
                _logger.exception(
                    '[ewt] event=ewt_compute_failed queue_id=%s', q.id)
                continue
            old_ewt = q.ewt_seconds or 0
            # Capture the prior `ewt_seconds_at` BEFORE the write so the
            # staleness assessment evaluates the PREVIOUS tick's age.
            # Checking after writing `now` would always resolve to "fresh".
            previous_at = q.ewt_seconds_at
            # Write only on change. The timestamp always advances (so
            # staleness clears) but we only touch the row when the value
            # actually changed.
            vals = {'ewt_seconds_at': now}
            if new_ewt != old_ewt:
                vals['ewt_seconds'] = new_ewt
                recomputed += 1
            else:
                unchanged += 1
            try:
                q.write(vals)
            except Exception:
                _logger.exception(
                    '[ewt] event=ewt_write_failed queue_id=%s', q.id)
                continue
            # Stale-flag warning for the PRIOR tick's age.
            threshold = q.ewt_stale_threshold_seconds or 240
            if old_ewt and previous_at and (
                    now - previous_at).total_seconds() > threshold:
                _logger.warning(
                    '[ewt] event=ewt_stale queue_id=%s age_seconds=%s',
                    q.id,
                    int((now - previous_at).total_seconds()))
                stale_warnings += 1

        # Heartbeat write for the health check.
        try:
            self.env['ir.config_parameter'].sudo().set_param(
                _HEARTBEAT_EWT, now.isoformat())
        except Exception:
            _logger.exception('[ewt] event=heartbeat_write_failed')

        _logger.info(
            '[ewt] event=ewt_cron_tick queues=%s recomputed=%s '
            'unchanged=%s stale_warnings=%s',
            len(queues), recomputed, unchanged, stale_warnings)
        return {
            'queues': len(queues),
            'recomputed': recomputed,
            'unchanged': unchanged,
        }
