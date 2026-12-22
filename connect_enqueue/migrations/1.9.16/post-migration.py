# -*- coding: utf-8 -*-
"""Stamp is_machine_state / agent_selectable onto an existing catalog.

data/activity_defaults.xml is noupdate="1", so new fields on seeded records
never reach an installed database from the data file. Without this, every
existing site would come up with the column defaults: nothing protected from
archiving and every status offered in the softphone picker, which is the
status quo this change exists to fix.
"""

# Set automatically by the dispatcher, a Twilio webhook, or a supervisor
# action. The code resolves these by XML id and the softphone reads them to
# render the agent's CURRENT status, so archiving one blanks the widget.
MACHINE_STATES = (
    'activity_ready', 'activity_offline', 'activity_talking',
    'activity_not_ready', 'activity_acw', 'activity_reserved',
    'activity_ringing', 'activity_in_meeting', 'activity_monitoring',
    'activity_coaching', 'activity_barged',
)

# Nothing an agent should ever pick by hand: choosing Talking or Barged is
# meaningless and desyncs the agent from the call they are supposed to be on.
NOT_SELECTABLE = (
    'activity_talking', 'activity_acw', 'activity_reserved',
    'activity_ringing', 'activity_monitoring', 'activity_coaching',
    'activity_barged',
)


def _stamp(cr, column, value, names):
    cr.execute(
        """
        UPDATE connect_agent_activity a
           SET {col} = %s
          FROM ir_model_data d
         WHERE d.model = 'connect.agent.activity'
           AND d.res_id = a.id
           AND d.module = 'connect_enqueue'
           AND d.name = ANY(%s)
        """.format(col=column),
        (value, list(names)),
    )


def migrate(cr, version):
    _stamp(cr, 'is_machine_state', True, MACHINE_STATES)
    _stamp(cr, 'agent_selectable', False, NOT_SELECTABLE)
