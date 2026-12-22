# -*- coding: utf-8 -*-
"""connect.sl.alert — open/cleared SL attainment alerts.

The :meth:`_cron_check_sl_alerts` cron (5-minute cadence) computes
15-minute rolling attainment per ``connect.sl.target`` row. When
attainment dips below ``alert_pct`` an alert row is opened; when it
recovers above ``target_pct`` the open alert is closed. State transitions
write the DB only when state actually changed; idempotent re-runs are
no-ops. Aggregate INFO logged once per cron tick (not per-target).
"""

import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


_HEARTBEAT_SL_ALERT = 'connect_enqueue.sl_alert_cron_last_run'

# 15-minute rolling window for attainment evaluation.
_SL_WINDOW_MINUTES = 15
# Quiet period default; operator can override via ir.config_parameter
# ``connect_enqueue.sl_alert_quiet_period_minutes``.
_SL_QUIET_PERIOD_MINUTES_DEFAULT = 15


def _quiet_period_minutes(env):
    """Read the quiet-period override or fall back to the default."""
    raw = env['ir.config_parameter'].sudo().get_param(
        'connect_enqueue.sl_alert_quiet_period_minutes', '')
    try:
        v = int(raw)
        if v >= 0:
            return v
    except (TypeError, ValueError):
        pass
    return _SL_QUIET_PERIOD_MINUTES_DEFAULT


class ConnectSlAlert(models.Model):
    _name = 'connect.sl.alert'
    _description = 'Service Level Alert'
    _inherit = ['mail.thread']
    _order = 'triggered_at desc, id desc'

    queue_id = fields.Many2one(
        'connect.queue', required=True, index=True, ondelete='cascade')
    # Stored related so supervisors can group / pivot by team without
    # dotted traversal in pivot column axis.
    team_id = fields.Many2one(
        'connect.team', related='queue_id.team_id',
        store=True, index=True, readonly=True)
    sl_target_id = fields.Many2one(
        'connect.sl.target', ondelete='set null', index=True,
        help='Target whose attainment dropped. Nullable when the target '
             'was deleted post-fire.')
    triggered_at = fields.Datetime(
        default=fields.Datetime.now, required=True, index=True)
    cleared_at = fields.Datetime(index=True)
    attainment_pct = fields.Float(
        help='Rolling attainment that triggered the alert.')
    target_pct = fields.Float(
        help='Configured target_pct at time of alert.')
    state = fields.Selection(
        [('open', 'Open'), ('cleared', 'Cleared')],
        default='open', required=True, index=True)
    # Legacy notes column retained read-only for history; new commentary
    # flows through chatter (`mail.thread`) so each entry carries author
    # + timestamp and is immutable post-write.
    notes = fields.Text(readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        """A newly-opened alert changes dashboard
        ``dashboard_alerts_open_count``. The cron path always creates
        with state='open' so any create here is a dashboard delta."""
        records = super().create(vals_list)
        if records:
            self.env['connect.queue'].sudo()._notify_dashboard_changed()
        return records

    def write(self, vals):
        """Emit a dashboard refresh whenever alert state actually
        transitions. Covers the cron clear path and the manual supervisor
        clear path. Dedup is handled in
        connect.queue._notify_dashboard_changed.
        """
        notify = False
        if 'state' in vals:
            new_state = vals['state']
            for rec in self:
                if rec.state != new_state:
                    notify = True
                    break
        res = super().write(vals)
        if notify:
            self.env['connect.queue'].sudo()._notify_dashboard_changed()
        return res

    def action_supervisor_clear(self):
        """Manual override — supervisor flags an open alert as cleared.

        Distinct from the cron path: the cron clears when attainment
        recovers above ``target_pct``. This method is the supervisor
        saying "this alert is no longer actionable" (false positive,
        queue out of service, scheduled maintenance, etc.) regardless of
        whether attainment has recovered. Provenance is recorded via
        chatter (mail.thread inheritance from 1.7.19) so audit can prove
        who cleared what when, even if state is later toggled.
        """
        self.ensure_one()
        if self.state != 'open':
            raise UserError(_(
                "Only open alerts can be manually cleared. "
                "This alert is already in state '%(state)s'.",
                state=self.state))
        now = fields.Datetime.now()
        self.write({
            'state': 'cleared',
            'cleared_at': now,
        })
        # Chatter post — the form wires the chatter widget.
        self.message_post(
            body=_(
                'Alert manually cleared by supervisor — attainment was '
                '%(attainment).1f%% (target %(target).1f%%) at clear '
                'time. Manual clear bypasses the recovery threshold.',
                attainment=self.attainment_pct or 0.0,
                target=self.target_pct or 0.0),
            subtype_xmlid='mail.mt_note')
        _logger.info(
            '[sl] event=sl_alert_manual_clear alert_id=%s queue_id=%s '
            'target_id=%s user_id=%s',
            self.id, self.queue_id.id,
            self.sl_target_id.id if self.sl_target_id else None,
            self.env.uid)
        return True

    @api.model
    def _cron_check_sl_alerts(self):
        """5-minute cron — evaluate 15-min rolling attainment per target.

        Aggregate INFO once per tick. DB write only on state change.
        Per-queue caching within the sweep. Heartbeat for health check.
        """
        Target = self.env['connect.sl.target'].sudo()
        now = fields.Datetime.now()
        window_start = now - timedelta(minutes=_SL_WINDOW_MINUTES)

        targets = Target.search([('enabled', '=', True)])
        opened = 0
        cleared = 0
        evaluated = 0

        # Per-queue caching across the sweep. Keyed by (queue_id, unit,
        # answered_within) to avoid recomputing the same SQL aggregate
        # when two targets share a window.
        agg_cache = {}

        for tgt in targets:
            evaluated += 1
            attainment = self._attainment_for_target(
                tgt, window_start, now, agg_cache)
            if attainment is None:
                _logger.debug(
                    '[sl] event=sl_attainment_skip target_id=%s '
                    'reason=no_data', tgt.id)
                continue

            open_alert = self.search([
                ('sl_target_id', '=', tgt.id),
                ('state', '=', 'open'),
            ], limit=1, order='triggered_at desc')

            if attainment < tgt.alert_pct:
                if open_alert:
                    # Already alerting; nothing to write.
                    _logger.debug(
                        '[sl] event=sl_alert_pending target_id=%s '
                        'attainment=%.1f', tgt.id, attainment)
                    continue
                # Quiet period: refuse to re-open if a recently-cleared
                # alert exists for this target. Configurable via
                # ir.config_parameter.
                quiet_cutoff = now - timedelta(
                    minutes=_quiet_period_minutes(self.env))
                recent = self.search([
                    ('sl_target_id', '=', tgt.id),
                    ('state', '=', 'cleared'),
                    ('cleared_at', '>=', quiet_cutoff),
                ], limit=1)
                if recent:
                    _logger.debug(
                        '[sl] event=sl_alert_quiet target_id=%s '
                        'cleared_at=%s', tgt.id,
                        recent.cleared_at.isoformat())
                    continue
                new_alert = self.create({
                    'queue_id': tgt.queue_id.id,
                    'sl_target_id': tgt.id,
                    'triggered_at': now,
                    'attainment_pct': attainment,
                    'target_pct': tgt.target_pct,
                    'state': 'open',
                })
                # Chatter timeline so compliance can prove *when* the
                # alert was raised (vs. notes Text which is mutable).
                new_alert.message_post(
                    body=_('Alert opened — attainment %.1f%% '
                           '< alert threshold %.1f%% '
                           '(target %.1f%%).')
                    % (attainment, tgt.alert_pct, tgt.target_pct),
                    subtype_xmlid='mail.mt_note')
                opened += 1
                _logger.warning(
                    '[sl] event=sl_alert queue_id=%s target_id=%s '
                    'attainment_pct=%.1f target_pct=%.1f',
                    tgt.queue_id.id, tgt.id, attainment, tgt.target_pct)
            elif attainment >= tgt.target_pct and open_alert:
                # Recovered — close the open alert.
                open_alert.write({
                    'state': 'cleared',
                    'cleared_at': now,
                })
                open_alert.message_post(
                    body=_('Alert cleared — attainment recovered to '
                           '%.1f%% (target %.1f%%).')
                    % (attainment, tgt.target_pct),
                    subtype_xmlid='mail.mt_note')
                cleared += 1
                _logger.info(
                    '[sl] event=sl_clear queue_id=%s target_id=%s '
                    'attainment_pct=%.1f', tgt.queue_id.id, tgt.id,
                    attainment)

        # Heartbeat for the health check.
        try:
            self.env['ir.config_parameter'].sudo().set_param(
                _HEARTBEAT_SL_ALERT, now.isoformat())
        except Exception:
            _logger.exception('[sl] event=heartbeat_write_failed')

        _logger.info(
            '[sl] event=sl_cron_tick targets_evaluated=%s '
            'opened=%s cleared=%s', evaluated, opened, cleared)
        return {
            'targets_evaluated': evaluated,
            'opened': opened,
            'cleared': cleared,
        }

    @api.model
    def _attainment_for_target(self, target, window_start, now,
                               agg_cache=None):
        """Compute rolling attainment % for one SL target.

        Returns float (0..100) or None when sample size is zero.
        Cache is keyed by (queue_id, unit, answered_within) so two
        targets sharing the same window share one SQL roundtrip.
        """
        unit_mult = {'seconds': 1, 'minutes': 60, 'hours': 3600}.get(
            target.unit, 1)
        threshold_seconds = (target.answered_within or 0) * unit_mult
        if threshold_seconds <= 0:
            return None
        cache_key = (
            target.queue_id.id, target.unit, target.answered_within)
        if agg_cache is not None and cache_key in agg_cache:
            return agg_cache[cache_key]
        # Raw SQL bypasses the ORM write buffer: task writes made earlier
        # in this transaction (assigned_at, state) are still pending and
        # would read back as their pre-write values.
        self.env['connect.task'].flush_model([
            'queue_id', 'task_channel', 'state', 'entered_at',
            'assigned_at', 'short_abandon',
        ])
        # Denominator must include only TERMINATED tasks, excluding
        # short-abandons. Standard ACD practice (Avaya CMS, Genesys):
        # pending tasks should NOT count against attainment;
        # short-abandons are operator-configured non-events.
        # Scope per task_channel so multiple targets per queue (one per
        # channel) don't Cartesian-explode.
        # target.task_channel == 'all' is the queue-wide aggregate; in
        # that case do NOT filter by task_channel so the row counts span
        # every channel.
        if target.task_channel == 'all':
            self.env.cr.execute("""
                SELECT
                    COUNT(*) FILTER (
                        WHERE state IN (
                            'completed', 'assigned', 'abandoned', 'failed')
                          AND assigned_at IS NOT NULL
                          AND NOT (state = 'abandoned' AND short_abandon = TRUE)
                    ) AS total,
                    COUNT(*) FILTER (
                        WHERE state IN ('completed', 'assigned')
                          AND assigned_at IS NOT NULL
                          AND EXTRACT(EPOCH FROM (assigned_at - entered_at))
                              <= %s
                    ) AS within
                FROM connect_task
                WHERE queue_id = %s
                  AND entered_at >= %s
                  AND entered_at <= %s
            """, (threshold_seconds, target.queue_id.id,
                  window_start, now))
        else:
            self.env.cr.execute("""
                SELECT
                    COUNT(*) FILTER (
                        WHERE state IN (
                            'completed', 'assigned', 'abandoned', 'failed')
                          AND assigned_at IS NOT NULL
                          AND NOT (state = 'abandoned' AND short_abandon = TRUE)
                    ) AS total,
                    COUNT(*) FILTER (
                        WHERE state IN ('completed', 'assigned')
                          AND assigned_at IS NOT NULL
                          AND EXTRACT(EPOCH FROM (assigned_at - entered_at))
                              <= %s
                    ) AS within
                FROM connect_task
                WHERE queue_id = %s
                  AND task_channel = %s
                  AND entered_at >= %s
                  AND entered_at <= %s
            """, (threshold_seconds, target.queue_id.id,
                  target.task_channel, window_start, now))
        row = self.env.cr.fetchone() or (0, 0)
        total, within = row[0] or 0, row[1] or 0
        if total == 0:
            result = None
        else:
            result = 100.0 * within / total
        if agg_cache is not None:
            agg_cache[cache_key] = result
        return result


class ConnectSlAttainment(models.Model):
    """Pivot-bound read model on the SL attainment SQL view.

    S1: refactored to use ``_table_query`` per Odoo 19 idiom. Precedent:
    /mnt/odoo/19.0/odoo/addons/sale/report/sale_report.py:241 — the SQL
    becomes a property on the SQL-view-backed model so the DDL is
    declared once, in code, and Postgres treats every SELECT as the
    "view" without us having to manage CREATE OR REPLACE VIEW separately.

    Denominator: only terminated tasks count toward `total`;
    short-abandons are excluded.
    Channel join: targets are matched per task_channel so multiple
    SL targets per queue (one per channel) don't Cartesian.
    """
    _name = 'connect.sl.attainment'
    _description = 'Service Level Attainment (SQL view)'
    _auto = False
    _order = 'bucket desc, queue_id'

    queue_id = fields.Many2one(
        'connect.queue', readonly=True, index=True)
    team_id = fields.Many2one(
        'connect.team', readonly=True, index=True,
        help='Sourced from connect_task.team_id (the stored related '
             'snapshot from the task\'s queue at task-create time).')
    sl_target_id = fields.Many2one(
        'connect.sl.target', readonly=True, index=True)
    bucket = fields.Datetime(readonly=True, index=True,
                             help='Hourly bucket (DATE_TRUNC).')
    target_seconds = fields.Integer(
        readonly=True,
        help='answered_within * unit-multiplier from the source target.')
    target_pct = fields.Float(readonly=True, aggregator='avg')
    answered_within_count = fields.Integer(
        readonly=True, aggregator='sum')
    total = fields.Integer(readonly=True, aggregator='sum')
    attainment_pct = fields.Float(
        readonly=True, aggregator='avg',
        help='100 * answered_within_count / total per bucket.')

    @property
    def _table_query(self):
        return """
            SELECT
                ROW_NUMBER() OVER (ORDER BY t.queue_id,
                    DATE_TRUNC('hour', t.entered_at), s.id) AS id,
                t.queue_id AS queue_id,
                t.team_id AS team_id,
                s.id AS sl_target_id,
                DATE_TRUNC('hour', t.entered_at) AS bucket,
                s.answered_within AS target_seconds,
                s.target_pct AS target_pct,
                COUNT(*) FILTER (
                    WHERE t.state IN ('completed', 'assigned')
                      AND t.assigned_at IS NOT NULL
                      AND EXTRACT(EPOCH FROM (t.assigned_at - t.entered_at))
                          <= (s.answered_within * CASE s.unit
                                WHEN 'minutes' THEN 60
                                WHEN 'hours' THEN 3600
                                ELSE 1 END)
                ) AS answered_within_count,
                COUNT(*) AS total,
                CASE WHEN COUNT(*) > 0 THEN
                    100.0 * COUNT(*) FILTER (
                        WHERE t.state IN ('completed', 'assigned')
                          AND t.assigned_at IS NOT NULL
                          AND EXTRACT(EPOCH FROM (
                              t.assigned_at - t.entered_at))
                              <= (s.answered_within * CASE s.unit
                                    WHEN 'minutes' THEN 60
                                    WHEN 'hours' THEN 3600
                                    ELSE 1 END)
                    )::float / COUNT(*)
                ELSE 0 END AS attainment_pct
            FROM connect_task t
            JOIN connect_sl_target s
                ON s.queue_id = t.queue_id
                AND s.enabled = TRUE
                AND (s.task_channel = t.task_channel
                     OR s.task_channel = 'all')
            WHERE t.entered_at >= NOW() - INTERVAL '7 days'
              AND t.state IN ('completed', 'assigned',
                              'abandoned', 'failed')
              AND t.assigned_at IS NOT NULL
              AND NOT (t.state = 'abandoned'
                       AND t.short_abandon = TRUE)
            GROUP BY t.queue_id, t.team_id, s.id,
                     DATE_TRUNC('hour', t.entered_at),
                     s.answered_within, s.unit, s.target_pct
        """
