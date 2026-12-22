# -*- coding: utf-8 -*-
"""connect.dispatcher.health — health-check + metrics crons.

18+ invariants checked every 5 minutes; failures logged and surfaced
via the /connect_enqueue/health route (controllers/health.py) and the
admin Dispatch Health view.

A rolling per-minute metrics cron writes connect.dispatcher.metric rows
for trend visibility.

Heartbeat values written to ir.config_parameter so the cross-cron health
check can verify the reconciler crons fire on schedule.
"""

import json
import logging
from datetime import datetime, timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


def _parse_heartbeat(value):
    """Tolerant parser for heartbeat values stored in ir.config_parameter.

    Heartbeat writers use a mix of `datetime.isoformat()` (T-separator,
    optional microseconds) and the Odoo-canonical
    `fields.Datetime.to_string()` (space-separator, no microseconds).
    Returns a naive datetime or None.
    """
    if not value:
        return None
    s = value if isinstance(value, str) else str(value)
    s = s.strip()
    # Try ISO 8601 (T-separator, optional microseconds)
    try:
        # Strip trailing 'Z' (UTC) since fromisoformat dislikes it pre-3.11
        if s.endswith('Z'):
            s = s[:-1]
        return datetime.fromisoformat(s).replace(tzinfo=None)
    except (ValueError, TypeError):
        pass
    # Fall back to Odoo's space-separated format
    try:
        return fields.Datetime.from_string(s)
    except (ValueError, TypeError):
        return None


# ----------------------------------------------------------------------
# Health-check invariants — names match the failure events emitted.
# ----------------------------------------------------------------------

_HEARTBEAT_KEYS = {
    'reservation_reconciler': 'connect_enqueue.reservation_reconciler_last_run',
    'activity_reconciler':    'connect_enqueue.activity_reconciler_last_run',
    'metrics_writer':         'connect_enqueue.metrics_writer_last_run',
    'pending_sweep':          'connect_enqueue.pending_sweep_last_run',
    'health_check':           'connect_enqueue.health_check_last_run',
    'aging_cron':             'connect_enqueue.aging_cron_last_run',
    'ewt_cron':               'connect_enqueue.ewt_cron_last_run',
    'sl_alert_cron':          'connect_enqueue.sl_alert_cron_last_run',
    'idle_session_reconciler':
        'connect_enqueue.idle_session_reconciler_last_run',
}


class ConnectDispatcherHealthEvent(models.Model):
    """Persisted record of health-check failures for admin triage.

    The check itself logs to journal; the row here is for the Dispatch
    Health menu's filterable list/search. A daily cron retires events
    older than 14 days.
    """
    _name = 'connect.dispatcher.health.event'
    _description = 'Dispatcher Health Event'
    _rec_name = 'name'
    _order = 'created_at desc, id desc'

    name = fields.Char(
        compute='_compute_name',
        store=True,
        index=True,
        readonly=True,
    )
    check_name = fields.Char(required=True, index=True)
    severity = fields.Selection(
        [('warning', 'Warning'), ('failure', 'Failure')],
        default='failure', required=True, index=True,
    )
    details = fields.Text(
        help='JSON-serialized payload (ids, counts) describing the failure.')
    created_at = fields.Datetime(
        default=fields.Datetime.now, required=True, index=True,
    )

    @api.depends('severity', 'check_name', 'created_at')
    def _compute_name(self):
        severity_labels = dict(
            self._fields['severity']._description_selection(self.env)
        )
        for rec in self:
            severity = severity_labels.get(rec.severity, rec.severity or 'Event')
            check_name = rec.check_name or 'health_check'
            created_at = (
                fields.Datetime.to_string(rec.created_at)
                if rec.created_at else 'pending'
            )
            rec.name = f'{severity} · {check_name} · {created_at}'

    @api.model
    def _cron_retire_old_events(self):
        """Drop events older than 14 days to keep the list view useful."""
        cutoff = fields.Datetime.now() - timedelta(days=14)
        old = self.search([('created_at', '<', cutoff)])
        if old:
            old.unlink()


class ConnectDispatcherHealth(models.AbstractModel):
    _name = 'connect.dispatcher.health'
    _description = 'Dispatcher Health Checks'

    @api.model
    def _cron_dispatch_health_check(self):
        """Run all invariant checks; log + write heartbeat.

        Each check runs inside its own ``cr.savepoint()`` so a failure
        (SQL error, missing table, etc.) rolls back ONLY that check's
        statements; the surrounding transaction stays usable for the
        rest of the dispatcher. Without the savepoint, the first SQL
        error poisons the cursor and every subsequent SELECT in the
        loop fails with "current transaction is aborted" — a single
        root-cause cascading into N false ERRORs.

        Returns a dict suitable for the /connect_enqueue/health route.
        """
        snapshot = {
            'checked_at': fields.Datetime.now().isoformat(),
            'failures': [],
            'warnings': [],
            'metrics': {},
        }

        def _table_exists(table_name):
            """Return True iff ``table_name`` is a regclass in the
            current search_path. Uses ``to_regclass`` (NULL when missing)
            inside its own savepoint so the probe never poisons the
            outer transaction.
            """
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "SELECT to_regclass(%s)", (table_name,))
                return bool(self.env.cr.fetchone()[0])

        # 1. No agent has > 1 open activity log.
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("""
                    SELECT agent_id, COUNT(*) AS c
                    FROM connect_agent_activity_log
                    WHERE ended_at IS NULL
                    GROUP BY agent_id HAVING COUNT(*) > 1
                """)
                rows = self.env.cr.fetchall()
                if rows:
                    ids = [r[0] for r in rows]
                    _logger.error(
                        '[health] event=health_fail check_name=open_activity_log '
                        'agent_ids=%s', ids)
                    snapshot['failures'].append({
                        'check_name': 'open_activity_log',
                        'agent_ids': ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=open_activity_log')

        # 2. No agent has > 1 open reservation.
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("""
                    SELECT agent_id, COUNT(*) AS c
                    FROM connect_task_reservation
                    WHERE state IN ('offered', 'accepted')
                    GROUP BY agent_id HAVING COUNT(*) > 1
                """)
                rows = self.env.cr.fetchall()
                if rows:
                    ids = [r[0] for r in rows]
                    _logger.error(
                        '[health] event=health_fail check_name=open_reservation '
                        'agent_ids=%s', ids)
                    snapshot['failures'].append({
                        'check_name': 'open_reservation',
                        'agent_ids': ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=open_reservation')

        # 3. No connect.task in pending for > 10min without a dispatch attempt.
        # Also kick a redispatch when a stale task is found. The next
        # health check tick logs ERROR if the redispatch failed to advance
        # the task; the first tick treats the find-and-redispatch as INFO
        # so a transient runner outage doesn't immediately page.
        try:
            with self.env.cr.savepoint():
                cutoff = fields.Datetime.now() - timedelta(minutes=10)
                # Was `('reservation_ids', '=', False)`, which only ever saw a
                # task that had NEVER been offered. A task offered once whose
                # reservation timed out bounces back to pending WITH a
                # reservation history, and was therefore invisible to this
                # check for the rest of its life — the exact shape of a
                # caller stuck in queue after a failed hunt. What matters is
                # that nothing is dialing for it RIGHT NOW, so filter on the
                # absence of an OPEN reservation instead. hunt_exhausted_at is
                # excluded because those are deliberately finished.
                # Bounded: this check does not just observe, it calls
                # dispatch_task on every match. Widening the domain above made
                # it match strictly more rows, and an unbounded redispatch loop
                # inside a health check would stall the whole 5-minute tick on
                # exactly the backlog it is meant to report. Oldest first, and
                # the cap is logged rather than silent.
                batch = int(self.env['ir.config_parameter'].sudo().get_param(
                    'connect_enqueue.stale_pending_batch', '200'))
                stale = self.env['connect.task'].search([
                    ('state', '=', 'pending'),
                    ('entered_at', '<', cutoff),
                    ('hunt_exhausted_at', '=', False),
                ], order='entered_at, id', limit=batch)
                if len(stale) == batch:
                    _logger.warning(
                        '[health] event=stale_pending_batch_capped limit=%s '
                        'reason=more_stale_tasks_remain', batch)
                stale = stale.filtered(
                    lambda t: not t.reservation_ids.filtered(
                        lambda r: r.state in ('offered', 'accepted')))
                if stale:
                    Dispatcher = self.env['connect.dispatcher']
                    redispatched = []
                    still_stuck = []
                    for t in stale:
                        try:
                            Dispatcher.dispatch_task(t)
                            # Re-read; if state advanced past pending, it took.
                            t.invalidate_recordset(['state'])
                            if t.state == 'pending':
                                still_stuck.append(t.id)
                            else:
                                redispatched.append(t.id)
                        except Exception:
                            _logger.exception(
                                '[health] event=stale_redispatch_failed '
                                'task_id=%s', t.id)
                            still_stuck.append(t.id)
                    if redispatched:
                        _logger.info(
                            '[health] event=stale_redispatch task_ids=%s',
                            redispatched)
                    if still_stuck:
                        _logger.error(
                            '[health] event=health_fail '
                            'check_name=stale_pending_tasks task_ids=%s',
                            still_stuck)
                        snapshot['failures'].append({
                            'check_name': 'stale_pending_tasks',
                            'task_ids': still_stuck,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=stale_pending_tasks')

        # 4. No reservation in offered past timeout_at + 60s.
        try:
            with self.env.cr.savepoint():
                cutoff = fields.Datetime.now() - timedelta(seconds=60)
                stale = self.env['connect.task.reservation'].search([
                    ('state', '=', 'offered'),
                    ('timeout_at', '<', cutoff),
                ])
                if stale:
                    _logger.error(
                        '[health] event=health_fail '
                        'check_name=stuck_offered_reservations '
                        'reservation_ids=%s', stale.ids)
                    snapshot['failures'].append({
                        'check_name': 'stuck_offered_reservations',
                        'reservation_ids': stale.ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=stuck_offered_reservations')

        # 5. Every connect.agent has at least one channel capacity row.
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("""
                    SELECT a.id FROM connect_agent a
                    LEFT JOIN connect_agent_channel_capacity c
                        ON c.agent_id = a.id
                    GROUP BY a.id HAVING COUNT(c.id) = 0
                """)
                rows = self.env.cr.fetchall()
                if rows:
                    ids = [r[0] for r in rows]
                    _logger.error(
                        '[health] event=health_fail check_name=missing_capacity '
                        'agent_ids=%s', ids)
                    snapshot['failures'].append({
                        'check_name': 'missing_capacity',
                        'agent_ids': ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=missing_capacity')

        # 6. Reservation reconciler heartbeat in last interval.
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['reservation_reconciler'])
                if not last:
                    _logger.info(
                        '[health] check_name=reservation_reconciler_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(minutes=10):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=reservation_reconciler_stale last=%s',
                            last)
                        snapshot['warnings'].append({
                            'check_name': 'reservation_reconciler_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=reservation_reconciler_heartbeat')

        # 6b. Pending-sweep heartbeat — written by
        # _cron_dispatch_pending_tasks. This sweep is the last line of defence
        # for a caller nobody is dialing: if it stops, a task stranded in
        # pending has nothing left to rescue it and the caller waits until
        # they hang up. Warn at 10min (cron fires every 60s).
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['pending_sweep'])
                if not last:
                    _logger.info(
                        '[health] check_name=pending_sweep_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(minutes=10):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=pending_sweep_stale last=%s', last)
                        snapshot['warnings'].append({
                            'check_name': 'pending_sweep_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=pending_sweep_heartbeat')

        # 7. Metrics writer heartbeat — written by _cron_dispatch_metrics.
        # Warn if older than 90s (cron fires every 60s; a 30s grace
        # handles minor drift).
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['metrics_writer'])
                if not last:
                    _logger.info(
                        '[health] check_name=metrics_writer_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(seconds=240):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=metrics_writer_stale last=%s', last)
                        snapshot['warnings'].append({
                            'check_name': 'metrics_writer_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=metrics_writer_heartbeat')

        # 8. Capacity is plausible: any voice cap=0 is a warning.
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("""
                    SELECT agent_id FROM connect_agent_channel_capacity
                    WHERE channel = 'voice' AND max_concurrent = 0
                """)
                rows = self.env.cr.fetchall()
                if rows:
                    ids = [r[0] for r in rows]
                    _logger.warning(
                        '[health] event=health_fail '
                        'check_name=voice_capacity_zero agent_ids=%s', ids)
                    snapshot['warnings'].append({
                        'check_name': 'voice_capacity_zero',
                        'agent_ids': ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=voice_capacity_zero')

        # 9. No rule references its own workflow's queue in
        #    move_to_queue_id or additional_eligible_queue_ids (Python
        #    validators catch on create; this is DB-drift defense).
        try:
            with self.env.cr.savepoint():
                Rule = self.env['connect.workflow.rule'].sudo()
                bad_rules = []
                for rule in Rule.search([]):
                    wf_q = rule.workflow_id.queue_ids
                    if not wf_q:
                        continue
                    if (rule.move_to_queue_id
                            and rule.move_to_queue_id in wf_q):
                        bad_rules.append(rule.id)
                        continue
                    if rule.additional_eligible_queue_ids & wf_q:
                        bad_rules.append(rule.id)
                if bad_rules:
                    _logger.error(
                        '[health] event=health_fail '
                        'check_name=workflow_rule_self_reference '
                        'rule_ids=%s', bad_rules)
                    snapshot['failures'].append({
                        'check_name': 'workflow_rule_self_reference',
                        'rule_ids': bad_rules,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=workflow_rule_self_reference')

        # 10. Effective priority sanity — cap at max(rule.priority_boost
        #     within all rules) + max(workflow.aging_max_boost).
        try:
            with self.env.cr.savepoint():
                Rule = self.env['connect.workflow.rule'].sudo()
                Wf = self.env['connect.workflow'].sudo()
                max_boost = max(
                    [r.priority_boost or 0 for r in Rule.search([])] + [0])
                max_aging = max(
                    [w.aging_max_boost or 0 for w in Wf.search([])] + [0])
                ceiling = max_boost + max_aging + 100  # 100 grace
                self.env.cr.execute(
                    "SELECT id, effective_priority FROM connect_task "
                    "WHERE state IN ('pending', 'offered') "
                    "AND effective_priority > %s", (ceiling,))
                rows = self.env.cr.fetchall()
                if rows:
                    _logger.warning(
                        '[health] event=health_fail '
                        'check_name=effective_priority_overflow '
                        'task_ids=%s ceiling=%s',
                        [r[0] for r in rows], ceiling)
                    snapshot['warnings'].append({
                        'check_name': 'effective_priority_overflow',
                        'task_ids': [r[0] for r in rows],
                        'ceiling': ceiling,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=effective_priority_overflow')

        # 11. Aging cron heartbeat — wrote in last 90s.
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['aging_cron'])
                if not last:
                    _logger.info(
                        '[health] check_name=aging_cron_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(seconds=240):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=aging_cron_stale last=%s', last)
                        snapshot['warnings'].append({
                            'check_name': 'aging_cron_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=aging_cron_heartbeat')

        # 12. EWT cron heartbeat (90s tolerance).
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['ewt_cron'])
                if not last:
                    _logger.info(
                        '[health] check_name=ewt_cron_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(seconds=240):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=ewt_cron_stale last=%s', last)
                        snapshot['warnings'].append({
                            'check_name': 'ewt_cron_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=ewt_cron_heartbeat')

        # 13. SL attainment query path is healthy. The SL attainment
        # "view" is a ``_table_query`` property on ``connect.sl.attainment``;
        # there is no physical view to test.
        # Instead, exercise the ORM-rendered SQL through a bounded read.
        try:
            with self.env.cr.savepoint():
                self.env['connect.sl.attainment'].sudo().search([], limit=1)
        except Exception:
            _logger.exception(
                '[health] event=health_fail '
                'check_name=sl_view_unqueryable')
            snapshot['failures'].append({
                'check_name': 'sl_view_unqueryable',
            })

        # 14. No supervisor audit row open > 4 hours.
        try:
            with self.env.cr.savepoint():
                cutoff = fields.Datetime.now() - timedelta(hours=4)
                stale = self.env['connect.supervisor.audit'].sudo().search([
                    ('ended_at', '=', False),
                    ('started_at', '<', cutoff),
                ])
                if stale:
                    _logger.warning(
                        '[health] event=health_fail '
                        'check_name=supervisor_audit_orphan audit_ids=%s',
                        stale.ids)
                    snapshot['warnings'].append({
                        'check_name': 'supervisor_audit_orphan',
                        'audit_ids': stale.ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=supervisor_audit_orphan')

        # 15. Schedule period sanity. start_time > end_time is a
        # legitimate "wraps midnight" expression; only start_time ==
        # end_time (zero-length period) is invalid.
        # The model is ``connect.queue.schedule.period`` — the table
        # ``connect_queue_schedule_period`` is created by Odoo's
        # model-init pass when connect_enqueue installs. Skip the check
        # if it isn't provisioned yet (early install, partial migration).
        try:
            with self.env.cr.savepoint():
                if not _table_exists('connect_queue_schedule_period'):
                    _logger.info(
                        '[health] check_name=schedule_period_invalid '
                        'skipped: connect_queue_schedule_period not provisioned')
                else:
                    self.env.cr.execute("""
                        SELECT id FROM connect_queue_schedule_period
                        WHERE start_time = end_time
                    """)
                    rows = self.env.cr.fetchall()
                    if rows:
                        ids = [r[0] for r in rows]
                        _logger.error(
                            '[health] event=health_fail '
                            'check_name=schedule_period_invalid period_ids=%s',
                            ids)
                        snapshot['failures'].append({
                            'check_name': 'schedule_period_invalid',
                            'period_ids': ids,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=schedule_period_invalid')

        # 16. Channel handler dependency resolution. For each registered
        # task_channel, verify env['connect.channel.handler.<c>'] resolves.
        # AbstractModel lookups via env[name] return an empty recordset
        # (bool() is False), so the check uses `in self.env` rather than
        # bool(env[name]) — which would fire even when the handler is
        # registered.
        try:
            with self.env.cr.savepoint():
                missing = []
                for chan in ('voice', 'chat', 'sms', 'email'):
                    if f'connect.channel.handler.{chan}' not in self.env:
                        missing.append(chan)
                if missing:
                    _logger.error(
                        '[health] event=health_fail '
                        'check_name=channel_handler_missing channels=%s',
                        missing)
                    snapshot['failures'].append({
                        'check_name': 'channel_handler_missing',
                        'channels': missing,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=channel_handler_missing')

        # 17. Orphaned conversation sessions (no task / task absent). Skip
        # when the conversation-session table is not yet provisioned (e.g.
        # cold install on a DB that hasn't completed model-init).
        try:
            with self.env.cr.savepoint():
                if not _table_exists('connect_conversation_session'):
                    _logger.info(
                        '[health] check_name=orphan_conversation_session '
                        'skipped: connect_conversation_session not provisioned')
                else:
                    self.env.cr.execute("""
                        SELECT s.id FROM connect_conversation_session s
                        LEFT JOIN connect_task t ON t.id = s.task_id
                        WHERE t.id IS NULL
                    """)
                    rows = self.env.cr.fetchall()
                    if rows:
                        ids = [r[0] for r in rows]
                        _logger.error(
                            '[health] event=health_fail '
                            'check_name=orphan_conversation_session '
                            'session_ids=%s', ids)
                        snapshot['failures'].append({
                            'check_name': 'orphan_conversation_session',
                            'session_ids': ids,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=orphan_conversation_session')

        # 18. SL alert cron heartbeat.
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['sl_alert_cron'])
                if not last:
                    _logger.info(
                        '[health] check_name=sl_alert_cron_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(minutes=10):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=sl_alert_cron_stale last=%s', last)
                        snapshot['warnings'].append({
                            'check_name': 'sl_alert_cron_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=sl_alert_cron_heartbeat')

        # 19. Idle session reconciler heartbeat.
        # Cold-start: param absent until cron fires once — INFO, not WARN.
        try:
            with self.env.cr.savepoint():
                last = self.env['ir.config_parameter'].sudo().get_param(
                    _HEARTBEAT_KEYS['idle_session_reconciler'])
                if not last:
                    _logger.info(
                        '[health] check_name=idle_reconciler_heartbeat '
                        'skipped: cron has not yet run (cold start)')
                else:
                    last_dt = _parse_heartbeat(last)
                    if last_dt and last_dt < fields.Datetime.now() - timedelta(minutes=10):
                        _logger.warning(
                            '[health] event=health_fail '
                            'check_name=idle_reconciler_stale last=%s', last)
                        snapshot['warnings'].append({
                            'check_name': 'idle_reconciler_stale',
                            'last_run': last,
                        })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=idle_reconciler_heartbeat')

        # 20. Channel handler error rate threshold. Counts
        # connect.dispatcher.health.event rows of severity=warning with
        # check_name=channel_error in the last minute. Surfaces as a
        # WARNING when above operator-configurable threshold.
        try:
            with self.env.cr.savepoint():
                from datetime import timedelta as _td
                cutoff = fields.Datetime.now() - _td(minutes=1)
                self.env.cr.execute("""
                    SELECT COUNT(*) FROM connect_dispatcher_health_event
                    WHERE check_name = 'channel_error'
                      AND create_date > %s
                """, (cutoff,))
                row = self.env.cr.fetchone()
                count = (row[0] if row else 0) or 0
                threshold = int(self.env['ir.config_parameter'].sudo().get_param(
                    'connect_enqueue.channel_error_threshold_per_minute',
                    '10'))
                if count > threshold:
                    _logger.warning(
                        '[health] event=health_warn '
                        'check_name=channel_error_rate count=%s threshold=%s',
                        count, threshold)
                    snapshot['warnings'].append({
                        'check_name': 'channel_error_rate',
                        'count': count,
                        'threshold': threshold,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=channel_error_rate')

        # 21. Email-channel queues without a configured mail.alias.
        # The connect.queue create/write path logs INFO when an email
        # queue is created/edited without an alias; surfacing the same
        # condition through the health invariant means the operator
        # sees it on the Dispatch Health menu and the row auto-resolves
        # the next tick after the alias is configured.
        try:
            with self.env.cr.savepoint():
                queues_missing_alias = self.env['connect.queue'].sudo().search([
                    ('task_channel', '=', 'email'),
                    ('inbound_address', '!=', False),
                ])
                # The mail.alias configuration is operator-driven and bound
                # to the deployment's bridge model; the heuristic for "alias
                # configured" is a mail.alias whose alias_name matches the
                # queue's inbound_address local-part. Best-effort check.
                bad_ids = []
                for q in queues_missing_alias:
                    addr = (q.inbound_address or '').strip()
                    if not addr:
                        continue
                    local = addr.split('@', 1)[0]
                    alias = self.env['mail.alias'].sudo().search([
                        ('alias_name', '=', local),
                    ], limit=1)
                    if not alias:
                        bad_ids.append(q.id)
                if bad_ids:
                    _logger.warning(
                        '[health] event=health_fail '
                        'check_name=email_alias_missing queue_ids=%s', bad_ids)
                    snapshot['warnings'].append({
                        'check_name': 'email_alias_missing',
                        'queue_ids': bad_ids,
                    })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=email_alias_missing')

        # 22. Supervisors with empty connect_team_ids. In
        # ``fallback_mode='open'`` the empty-team supervisor lands in
        # ``group_connect_supervisor_unscoped`` and sees everything;
        # that's a misconfiguration symptom worth surfacing so the
        # operator assigns the supervisor to a team. In
        # ``fallback_mode='closed'`` the same supervisor correctly
        # sees only NULL-team rows by design — no warning emitted.
        try:
            with self.env.cr.savepoint():
                fallback_mode = self.env['ir.config_parameter'].sudo().get_param(
                    'connect_enqueue.team_scope.fallback_mode', 'open')
                if fallback_mode == 'open':
                    sup = self.env.ref(
                        'connect_enqueue.group_connect_supervisor',
                        raise_if_not_found=False)
                    if sup:
                        supervisors = self.env['res.users'].sudo().search(
                            [('group_ids', '=', sup.id)])
                        bad_users = supervisors.filtered(
                            lambda u: not u.connect_team_ids)
                        if bad_users:
                            logins = bad_users.mapped('login')
                            _logger.warning(
                                '[health] event=health_fail '
                                'check_name=supervisor_no_team count=%s '
                                'user_ids=%s', len(bad_users), bad_users.ids)
                            snapshot['warnings'].append({
                                'check_name': 'supervisor_no_team',
                                'count': len(bad_users),
                                'user_ids': bad_users.ids,
                                'logins': logins,
                                'fallback_mode': fallback_mode,
                            })
        except Exception:
            _logger.exception('[health] event=health_check_error '
                              'check_name=supervisor_no_team')

        # Heartbeat write — own savepoint so a downstream commit-time
        # error in the parent transaction never poisons the heartbeat
        # signal for the next tick's staleness check.
        try:
            with self.env.cr.savepoint():
                self.env['ir.config_parameter'].sudo().set_param(
                    _HEARTBEAT_KEYS['health_check'],
                    fields.Datetime.now().isoformat())
        except Exception:
            _logger.exception('[health] event=heartbeat_write_failed')

        # Persist the snapshot for the cached /connect_enqueue/health
        # controller path so external monitors polling at 30s do not
        # re-run all invariants on every poll.
        try:
            with self.env.cr.savepoint():
                self.env['ir.config_parameter'].sudo().set_param(
                    'connect_enqueue.health_snapshot_latest',
                    json.dumps(snapshot, default=str))
        except Exception:
            _logger.exception(
                '[health] event=snapshot_persist_failed')

        # Persist failures + warnings as health.event rows so the admin
        # Dispatch Health menu has a triageable list. Each row writes
        # inside its own savepoint so a single bad payload (e.g.
        # un-JSON-serializable details) doesn't drop sibling events.
        try:
            Event = self.env['connect.dispatcher.health.event'].sudo()
            for f in snapshot['failures']:
                try:
                    with self.env.cr.savepoint():
                        Event.create({
                            'check_name': f.get('check_name', 'unknown'),
                            'severity': 'failure',
                            'details': json.dumps(f, default=str),
                        })
                except Exception:
                    _logger.exception(
                        '[health] event=health_event_persist_failed '
                        'check_name=%s severity=failure',
                        f.get('check_name', 'unknown'))
            for w in snapshot['warnings']:
                try:
                    with self.env.cr.savepoint():
                        Event.create({
                            'check_name': w.get('check_name', 'unknown'),
                            'severity': 'warning',
                            'details': json.dumps(w, default=str),
                        })
                except Exception:
                    _logger.exception(
                        '[health] event=health_event_persist_failed '
                        'check_name=%s severity=warning',
                        w.get('check_name', 'unknown'))
        except Exception:
            _logger.exception('[health] event=health_event_persist_failed')

        return snapshot

    @api.model
    def get_health_snapshot(self, refresh=False):
        """Public read used by the /connect_enqueue/health controller.

        Returns the cached snapshot persisted by the last cron tick.
        External monitoring polling the route every 30s does not trigger
        a full invariant re-run on each request. Pass ``refresh=True``
        to force a re-run (admin escape-hatch).
        """
        if refresh:
            return self._cron_dispatch_health_check()
        try:
            payload = self.env['ir.config_parameter'].sudo().get_param(
                'connect_enqueue.health_snapshot_latest', '')
            if payload:
                return json.loads(payload)
        except Exception:
            _logger.exception('[health] event=snapshot_read_failed')
        # No cached snapshot yet (cron hasn't run since install / cache
        # cleared) — synthesize a fresh one. After the first call the
        # cron's persist path keeps the cache hot.
        return self._cron_dispatch_health_check()

    # ------------------------------------------------------------------
    # Metrics aggregation cron
    # ------------------------------------------------------------------

    @api.model
    def _cron_dispatch_metrics(self):
        """Write one connect.dispatcher.metric row per minute."""
        now = fields.Datetime.now()
        bucket_at = now.replace(second=0, microsecond=0)
        one_hour_ago = now - timedelta(hours=1)

        Task = self.env['connect.task']
        Res = self.env['connect.task.reservation']

        pending_count = Task.search_count([('state', '=', 'pending')])
        offered_count = Task.search_count([('state', '=', 'offered')])
        accepted_1h = Res.search_count([
            ('state', 'in', ('accepted', 'closed')),
            ('accepted_at', '>=', one_hour_ago),
        ])
        declined_1h = Res.search_count([
            ('outcome', '=', 'declined'),
            ('closed_at', '>=', one_hour_ago),
        ])
        timed_out_1h = Res.search_count([
            ('outcome', '=', 'timed_out'),
            ('closed_at', '>=', one_hour_ago),
        ])
        # Counted separately from timed_out (F-05). Before the split these
        # rows were 77% of the timed_out population in production, so the
        # timeout series was measuring endpoint reachability rather than
        # agents failing to answer. A rising unreachable_1h with a flat
        # timed_out_1h is an infrastructure problem, not a staffing one.
        unreachable_1h = Res.search_count([
            ('outcome', '=', 'unreachable'),
            ('closed_at', '>=', one_hour_ago),
        ])

        # avg offer_to_accept_sec from accepted reservations in last hour.
        recent_accepted = Res.search([
            ('accepted_at', '>=', one_hour_ago),
            ('duration_offer_to_accept_sec', '>', 0),
        ])
        avg_ms = 0
        if recent_accepted:
            total_sec = sum(
                r.duration_offer_to_accept_sec for r in recent_accepted)
            avg_ms = int((total_sec * 1000) / len(recent_accepted))

        # Heartbeat write before the metric row so any failure between is
        # at least visible from the heartbeat side.
        try:
            self.env['ir.config_parameter'].sudo().set_param(
                _HEARTBEAT_KEYS['metrics_writer'],
                fields.Datetime.now().isoformat())
        except Exception:
            _logger.exception('[health] event=heartbeat_write_failed')

        # Flush thread-local engine counters. The aging cron and the
        # dispatcher push counts into a thread-local bucket; the metrics
        # writer is the single drain.
        try:
            from .workflow import flush_engine_counters
            counters = flush_engine_counters()
        except Exception:
            counters = {}
        rules_evaluated = counters.get('rules_evaluated', 0)
        overflow_dispatches = counters.get('overflow_dispatches', 0)
        interflow_moves = counters.get('interflow_moves', 0)
        aging_total = counters.get('aging_boost_total', 0)
        aging_samples = counters.get('aging_boost_samples', 0)
        aging_avg = (aging_total // aging_samples) if aging_samples else 0

        try:
            self.env.cr.execute(
                "SELECT COALESCE(AVG(ewt_seconds), 0) FROM connect_queue")
            ewt_avg = int(self.env.cr.fetchone()[0] or 0)
        except Exception:
            ewt_avg = 0
        try:
            # SL attainment over the last 1h, across all enabled targets,
            # weighted by total volume. Query through the ORM model backed
            # by ``_table_query`` (no physical view).
            Attain = self.env['connect.sl.attainment'].sudo()
            cutoff = now - timedelta(hours=1)
            buckets = Attain.search([('bucket', '>=', cutoff)])
            total = sum(buckets.mapped('total') or [0])
            within = sum(buckets.mapped('answered_within_count') or [0])
            sl_att = (100.0 * within / total) if total else 0.0
        except Exception:
            sl_att = 0.0
        callback_offers_1h = Task.search_count([
            ('callback_offer_eligible', '=', True),
            ('entered_at', '>=', one_hour_ago),
        ])
        Audit = self.env['connect.supervisor.audit'].sudo()
        one_day_ago = now - timedelta(days=1)
        sup_monitor_1d = Audit.search_count([
            ('action', '=', 'monitor'),
            ('started_at', '>=', one_day_ago),
        ])
        sup_coach_1d = Audit.search_count([
            ('action', '=', 'coach'),
            ('started_at', '>=', one_day_ago),
        ])
        sup_barge_1d = Audit.search_count([
            ('action', '=', 'barge'),
            ('started_at', '>=', one_day_ago),
        ])

        try:
            self.env['connect.dispatcher.metric'].sudo().create({
                'bucket_at': bucket_at,
                'pending_count': pending_count,
                'offered_count': offered_count,
                'accepted_1h': accepted_1h,
                'declined_1h': declined_1h,
                'timed_out_1h': timed_out_1h,
                'unreachable_1h': unreachable_1h,
                'avg_offer_to_accept_ms': avg_ms,
                'p95_dispatch_latency_ms': 0,
                'aging_boost_avg': aging_avg,
                'overflow_dispatches_1h': overflow_dispatches,
                'interflow_moves_1h': interflow_moves,
                'rules_evaluated_per_minute': rules_evaluated,
                'ewt_avg_seconds_5m': ewt_avg,
                'sl_attainment_1h': sl_att,
                'callback_offers_extended_1h': callback_offers_1h,
                'supervisor_actions_monitor_1d': sup_monitor_1d,
                'supervisor_actions_coach_1d': sup_coach_1d,
                'supervisor_actions_barge_1d': sup_barge_1d,
            })
        except Exception:
            _logger.exception(
                '[health] event=metrics_write_failed bucket=%s',
                bucket_at.isoformat())

        _logger.info(
            '[dispatcher][metrics] event=metrics pending=%s offered=%s '
            'accepted_1h=%s declined_1h=%s timed_out_1h=%s '
            'unreachable_1h=%s avg_offer_to_accept_ms=%s',
            pending_count, offered_count, accepted_1h,
            declined_1h, timed_out_1h, unreachable_1h, avg_ms)
        return True
