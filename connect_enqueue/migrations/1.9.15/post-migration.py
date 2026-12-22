# -*- coding: utf-8 -*-
ARCHIVE_XMLIDS = (
    'connect_enqueue.activity_training',
    'connect_enqueue.activity_consult',
    'connect_enqueue.activity_outbound',
)


def migrate(cr, version):
    """Archive the three never-auto-set activities on existing installs.

    data/activity_defaults.xml is noupdate="1", so flipping `active` there
    only reaches fresh databases. Existing sites carry the full 16-entry
    catalog into the softphone picker, which is the clutter reported on the
    2026-07-22 call ("do we have to have all those options?").

    Training / Consult / Outbound are the only three the code never places an
    agent into, so archiving them cannot desync the state machine or blank the
    widget's current-status lookup. Every other status stays active.

    A site that actually uses one is left alone: if any agent has ever been
    logged in a status, that status is kept active. Better a little clutter
    than silently removing a status somebody's reporting depends on.
    """
    cr.execute(
        """
        UPDATE connect_agent_activity a
           SET active = FALSE
          FROM ir_model_data d
         WHERE d.model = 'connect.agent.activity'
           AND d.res_id = a.id
           AND d.module || '.' || d.name = ANY(%s)
           AND a.active
           AND NOT EXISTS (
                 SELECT 1 FROM connect_agent_activity_log l
                  WHERE l.activity_id = a.id
               )
        """,
        (list(ARCHIVE_XMLIDS),),
    )
