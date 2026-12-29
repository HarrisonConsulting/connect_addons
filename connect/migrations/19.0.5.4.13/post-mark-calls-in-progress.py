# -*- coding: utf-8 -*-
"""A campaign call that is up during the upgrade keeps its contact from being dialed again."""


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
