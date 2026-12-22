# -*- coding: utf-8 -*-
"""Reclassify historical instant-dial-failures from `timed_out` to
`unreachable` (F-05 / B-05).

Why migrate rather than accept a discontinuity
----------------------------------------------
`timed_out` is not a display label, it is a metric series. `health.py`'s
per-minute `timed_out_1h` counter and the `connect.dispatcher.metric` pivot
are read as "agents are not answering", which is a staffing conclusion. In
production 77% of the 7,226 `timed_out` reservations over a fortnight closed
in under five seconds against a 30s configured `reservation_timeout_seconds`
(mean time open 2.9s) — they are endpoint failures, an infrastructure
conclusion. Leaving them in place means every dashboard that spans the
upgrade shows a cliff in `timed_out` and reads it as "the staffing problem
fixed itself", which is the opposite of true. Rewriting them makes the
series continuous and correct on both sides of the upgrade.

Why it is safe to rewrite
-------------------------
The predicate below is exactly the one `channel._agent_leg_failure_outcome`
now applies live, so this is the same classification applied retroactively,
not a new judgement:

  - voice channel only. `channel_chat._close('timed_out')` and
    `conversation_session` close non-voice reservations as `timed_out` for
    reasons that have nothing to do with a Twilio dial leg, and those must
    not move.
  - `agent_call_sid IS NOT NULL` — there really was an outbound dial.
  - closed strictly before `timeout_at`, so anything the reservation
    reconciler swept as a genuine expiry is untouched.
  - open for less than the queue's own `unreachable_grace_seconds`.

Only `outcome` moves. No behavioural column (`state`, `closed_at`,
`task.state`) is touched, so nothing re-enters a dispatch path. The one
behavioural read of historical outcomes is
`task_reservation._maybe_auto_not_ready`, which scans a one-hour window and
counts `timed_out`, `unreachable` and `declined` identically — so its result
is invariant under this rewrite.

Rows on queues configured with `unreachable_grace_seconds = 0` are left
alone, matching the live code's "0 disables the split".
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        # Fresh install — nothing historical to reclassify.
        return

    cr.execute("""
        UPDATE connect_task_reservation r
           SET outcome = 'unreachable'
          FROM connect_task t
          JOIN connect_queue q ON q.id = t.queue_id
         WHERE r.task_id = t.id
           AND r.outcome = 'timed_out'
           AND r.state = 'closed'
           AND COALESCE(r.channel, 'voice') = 'voice'
           AND r.agent_call_sid IS NOT NULL
           AND r.offered_at IS NOT NULL
           AND r.closed_at IS NOT NULL
           AND r.timeout_at IS NOT NULL
           AND r.closed_at < r.timeout_at
           AND COALESCE(q.unreachable_grace_seconds, 0) > 0
           AND EXTRACT(EPOCH FROM (r.closed_at - r.offered_at))
               < COALESCE(q.unreachable_grace_seconds, 0)
    """)
    _logger.info(
        '[migration] connect_enqueue 1.10.0: reclassified %s reservation(s) '
        'timed_out -> unreachable', cr.rowcount)
