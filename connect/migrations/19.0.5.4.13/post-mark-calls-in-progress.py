# -*- coding: utf-8 -*-
"""Give the contacts of existing campaigns their place under the in-call rule.

A call that is up during the upgrade keeps its contact from being dialed
again. A contact that answered without a choice held its line for good and was
never retried; it stays closed, with its status. Whoever was called already
waits for a person to run the campaign again.
"""


def migrate(cr, version):
    cr.execute("""
        UPDATE connect_callout_contact contact
           SET in_call = true
          FROM connect_callout callout
         WHERE callout.id = contact.callout
           AND callout.status IN ('running', 'paused')
           AND contact.call_sid IS NOT NULL
           AND contact.status NOT IN ('completed', 'busy', 'no-answer', 'canceled', 'failed',
                                      'blocked', 'not-validated')
    """)
    cr.execute("UPDATE connect_callout_contact SET waits_for_run = true WHERE current_attempt > 0")
    cr.execute("""
        UPDATE connect_callout_contact
           SET skip = true
         WHERE call_sid IS NOT NULL
           AND status = 'not-validated'
    """)
