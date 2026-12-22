# -*- coding: utf-8 -*-
"""1.7.11 pre-migrate — drop stale inherit views before parent restructure.

The 1.7.11 UX restructure renamed pages on `connect.queue` form (e.g.
`phase2_routing` -> `routing`). Inherit views from prior versions held
xpaths into the old page names; they sit in `ir_ui_view` until module
update re-loads their XML.

Odoo loads files in __manifest__.py order: queue.xml (parent) before
workflow.xml (inherit). When queue.xml writes the new parent view,
Odoo validates ALL existing inherits against it. Stale DB records
with old xpaths fail validation BEFORE the new XML for those inherits
gets a chance to load.

Solution: delete the stale inherit-view rows + their ir.model.data
pointers BEFORE the parent view is touched. Module load then re-creates
them fresh with the new xpaths.

This is idempotent: missing rows are no-ops.
"""

import logging

_logger = logging.getLogger(__name__)


# Inherit views that referenced page names removed in 1.7.11.
# Listed by xml_id (module = connect_enqueue).
_STALE_INHERITS = [
    'queue_form_phase3',
]


def migrate(cr, version):
    if not version:
        return
    for xmlid in _STALE_INHERITS:
        cr.execute("""
            SELECT res_id FROM ir_model_data
             WHERE module = %s AND name = %s
        """, ('connect_enqueue', xmlid))
        row = cr.fetchone()
        if not row:
            continue
        view_id = row[0]
        cr.execute('DELETE FROM ir_ui_view WHERE id = %s', (view_id,))
        cr.execute("""
            DELETE FROM ir_model_data
             WHERE module = %s AND name = %s
        """, ('connect_enqueue', xmlid))
        _logger.info(
            '[migration:1.7.11] event=stale_inherit_dropped xmlid=%s '
            'view_id=%s', xmlid, view_id)
