"""A caller who overflowed into a callback has left the queue.

Tasks with a callback promised that still read as pending end as timed out, so
they no longer count in a caller's position. The PIN redeems a timed out task
the same way, and redeeming it clears the promise, so a caller holding now is
never matched.
"""


def migrate(cr, version):
    cr.execute("""
        UPDATE connect_task t
           SET state = 'timed_out',
               ended_at = COALESCE(
                   t.ended_at, t.hunt_exhausted_at, t.callback_sent_at)
         WHERE t.state = 'pending'
           AND t.callback_requested
           AND NOT EXISTS (
               SELECT 1 FROM connect_task_reservation r
                WHERE r.task_id = t.id AND r.state IN ('offered', 'accepted'))
    """)
