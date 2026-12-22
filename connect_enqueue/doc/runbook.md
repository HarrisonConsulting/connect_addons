# connect_enqueue Operator Runbook

For each scenario: log-line keyword to grep, admin UI surface, and the
remediation. Most issues are auto-recovered by background crons; the
runbook covers the cases where operator intervention is the fix.

## 1. "Agent stuck in Talking activity for 2+ hours"

- **Health check**: `open_activity_log` (Phase 2) — fires when an agent
  has more than one open `connect.agent.activity.log` row.
- **Auto-recovery**: `_cron_reconcile_stuck_activities` runs every
  minute and closes stuck logs based on
  `agent.activity_id.timeout_seconds + grace`.
- **Log line**: `[health] event=health_fail check_name=open_activity_log`
- **Operator action**: `Settings -> Connect Enqueue -> Dispatch Health`
  filtered by `check_name=open_activity_log`. If the reconciler isn't
  running, look for `reservation_reconciler_no_heartbeat` /
  `idle_reconciler_no_heartbeat`.

## 2. "Caller hears dead air during bridge"

- **Log line**: `[webhooks] event=bridge_status` at ERROR; key fields
  are `caller_sid` and `agent_call_sid`.
- **Likely cause**: agent leg lost connectivity, OR conference SID
  stale on the Twilio side.
- **Operator action**: `Connect Tasks` -> filter `state=offered AND
  is_bridge=True`; manually close the affected reservation via the
  reservation list view if the conference is gone.

## 3. "SL alert fired for queue X"

- **Log line**: `[sl_alert] event=sl_alert queue_id=X attainment_pct=Y
  target_pct=Z`.
- **Admin UI**: `Settings -> Connect Enqueue -> SL Alerts` shows open
  alerts.
- **Operator action**: investigate root cause (low staffing, surge
  volume, configuration drift). Alert auto-clears when attainment
  recovers above `target_pct` for the configured quiet period.

## 4. "Reconciler cron didn't fire in last interval"

- **Health check**: `*_reconciler_no_heartbeat` (e.g.
  `reservation_reconciler_no_heartbeat`,
  `idle_reconciler_no_heartbeat`).
- **Likely cause**: queue_job runner dead, OR `ir.cron` worker dead.
- **Operator action**: `gdo session` to check; restart the worker;
  verify the relevant `ir.cron` records are `active=True`.

## 5. "Migration to 1.7.0 / 1.7.1 aborted on N in-flight reservations"

- **Cause**: the pre-migrate refuses if any reservations are `offered`
  or `accepted` at upgrade time (data-safety invariant).
- **Remediation**: wait roughly 60s for the reservation reconciler to
  time out outstanding offers, then retry the upgrade. Manual fallback:
  `UPDATE connect_task_reservation SET state='closed', outcome='revoked'
  WHERE state IN ('offered','accepted')` — but document who/why and tell
  the customer; this revokes live offers.

## 6. "Supervisor audit row open > 4 hours"

- **Health check**: `supervisor_audit_orphan` (Phase 4).
- **Likely cause**: supervisor's leg hung up but the status webhook did
  not fire.
- **Operator action**: `Connect Supervisor Audit` -> filter
  `ended_at = False`; manually close affected rows. If the pattern
  persists, verify the `/twilio/webhook/queue/supervisor_status`
  webhook URL is reachable from Twilio.

## 7. "Workflow rule self-reference detected"

- **Health check**: `workflow_rule_self_reference` (Phase 3).
- **Cause**: rare DB-drift defense; the ORM `@api.constrains`
  validators prevent at create/write time.
- **Operator action**: investigate the affected `connect.workflow.rule`
  row; remove the self-reference manually (interflow / overflow
  references back to one of the workflow's own queues).

## 8. "Email queue alias missing"

- **Health check**: `email_alias_missing` (B7, 1.7.1) — fires when a
  queue with `task_channel='email'` and a configured `inbound_address`
  has no matching `mail.alias`.
- **Operator action**: create a `mail.alias` whose `alias_name` matches
  the local-part of the queue's `inbound_address`, bound to the
  deployment's bridge model (helpdesk.ticket / crm.lead / custom).
- The warning auto-clears the next health-cron tick after the alias is
  configured.

## 9. "Channel error rate elevated"

- **Health check**: `channel_error_rate` (B3, 1.7.1) — counts
  `channel_error` `health.event` rows over the last minute.
- **Threshold**: `ir.config_parameter`
  `connect_enqueue.channel_error_threshold_per_minute` (default 10).
- **Operator action**: `Settings -> Connect Enqueue -> Dispatch Health`,
  filter `check_name=channel_error severity=warning` and inspect
  `details` for the failing channel + handler reason. Rate-limit
  responses (Twilio 429 on chat / SMS) are the most common cause; check
  the Twilio console for account-level throttling.

## 10. "Agent stuck in Talking, queue wedged (every caller abandons)"

- **Symptom**: an agent shows 'Talking' long after their call ended;
  `can_be_assigned=False` for that agent so the dispatcher reports
  `no_candidates` and later callers hold then abandon. Tasks linger in
  'assigned' with no live call.
- **Root cause (fixed in 1.9.5)**: a connected per-conference voice call
  ended but the terminal callstatus / conference signal was missed, so the
  reservation never closed → the task was never finalized and the agent was
  never wrapped. 'Talking' has no timeout, so the normal reconciler could
  not rescue it.
- **Auto-recovery**: `_reconcile_stuck_talking` (inside
  `_cron_reconcile_stuck_activities`, every minute) force-wraps a Talking
  agent **only** when they have NO open reservation (offered/accepted) AND
  `activity_changed_at` is older than `connect_enqueue.max_talk_seconds`
  (default `14400` = 4h). The open-reservation guard guarantees a live
  queue call is never cut.
- **Trade-off**: a DIRECT (non-queue) softphone call also parks the agent
  in Talking with no reservation and is indistinguishable from a stranded
  one — the generous 4h ceiling is what protects those calls. Lower
  `connect_enqueue.max_talk_seconds` only if your shop has no calls that
  legitimately run that long.
- **Log line**: `[reconciler] event=stuck_talking_reconciled agent_id=...
  max_talk_seconds=...`. The connected-call close itself logs
  `[reservation] event=res_closed ... outcome=completed` and (redundant
  finalize signal) `[webhooks] event=conference_exit_finalized`.
- **Operator action**: usually none — the cron clears it within a minute
  of crossing the ceiling. To recover immediately, supervisor break-glass
  `Force Not Ready` then `Ready` on the agent, or close the stale
  reservation from the reservation list view.
