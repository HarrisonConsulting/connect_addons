# -*- coding: utf-8 -*-
"""1.7.19 post-migrate — seed existing connect.sl.alert notes as chatter.

Q2 of the 1.7.18 SME review concluded that editable Text notes do not
hold up against compliance audit (a note written at 14:40 cannot be
distinguished from one rewritten at 15:30). The model now inherits
mail.thread; new commentary flows through chatter.

For pre-1.7.19 rows that already carry a notes value, post a single
mail.message on the alert so the chatter timeline isn't blank for
historical rows. The original `notes` column is retained read-only so
the unstructured text stays readable in the UI.

Idempotent — re-runs are safe because the seeded message uses a
recognisable body prefix; we skip rows where that message already
exists.
"""

import logging

_logger = logging.getLogger(__name__)


_SEED_PREFIX = '[migrated 1.7.19] '


def migrate(cr, version):
    if not version:
        return
    cr.execute("""
        SELECT id, notes
          FROM connect_sl_alert
         WHERE notes IS NOT NULL
           AND btrim(notes) <> ''
    """)
    rows = cr.fetchall()
    if not rows:
        _logger.info('[migration:1.7.19] event=sl_alert_notes_empty')
        return

    # Resolve the model id once for the polymorphic mail_message.
    cr.execute(
        "SELECT id FROM ir_model WHERE model = %s", ('connect.sl.alert',))
    model_row = cr.fetchone()
    if not model_row:
        _logger.warning(
            '[migration:1.7.19] event=sl_alert_model_missing '
            'rows=%s', len(rows))
        return
    model_id = model_row[0]

    seeded = 0
    skipped = 0
    for alert_id, notes in rows:
        cr.execute("""
            SELECT 1 FROM mail_message
             WHERE model = %s AND res_id = %s
               AND body LIKE %s
             LIMIT 1
        """, ('connect.sl.alert', alert_id, '%' + _SEED_PREFIX + '%'))
        if cr.fetchone():
            skipped += 1
            continue
        body = ('<p>' + _SEED_PREFIX
                + (notes or '').replace('<', '&lt;').replace('>', '&gt;')
                + '</p>')
        cr.execute("""
            INSERT INTO mail_message
                (model, res_id, message_type, subtype_id, body,
                 author_id, date, create_date, write_date,
                 create_uid, write_uid)
            VALUES (%s, %s, 'comment',
                    (SELECT id FROM mail_message_subtype
                      WHERE name = 'Note' LIMIT 1),
                    %s, NULL, NOW(), NOW(), NOW(), 1, 1)
        """, ('connect.sl.alert', alert_id, body))
        seeded += 1

    _logger.info(
        '[migration:1.7.19] event=sl_alert_notes_seeded '
        'seeded=%s skipped=%s model_id=%s',
        seeded, skipped, model_id)
