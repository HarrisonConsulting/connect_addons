# -*- coding: utf-8 -*-
"""Mark connect_enqueue and connect_callout uninstalled once nothing needs them.

connect holds everything they held. A retired module stays installed while an
installed module outside the two still depends on it, so that module goes on
loading; it retires on the next update of connect after that dependency is
dropped. Retiring removes the module's own dependency rows, so it no longer
pulls in what it once needed. Runs after every module has loaded, so the
update's own loading never sees a module it skipped.

Delete with the two module directories once every database has retired them.
"""

import logging

_logger = logging.getLogger(__name__)

RETIRED = ('connect_enqueue', 'connect_callout')


def migrate(cr, version):
    cr.execute(
        "SELECT id, name FROM ir_module_module WHERE name IN %s AND state != 'uninstalled'",
        [RETIRED])
    for module_id, name in cr.fetchall():
        cr.execute(
            """
            SELECT m.name
              FROM ir_module_module m
              JOIN ir_module_module_dependency d ON d.module_id = m.id
             WHERE d.name = %s
               AND m.name NOT IN %s
               AND m.state IN ('installed', 'to upgrade', 'to install')
            """, [name, RETIRED])
        dependents = [dependent for (dependent,) in cr.fetchall()]
        if dependents:
            _logger.info('%s stays installed while %s depend on it', name, ', '.join(dependents))
            continue
        cr.execute(
            "UPDATE ir_module_module SET state = 'uninstalled', latest_version = NULL WHERE id = %s",
            [module_id])
        cr.execute('DELETE FROM ir_module_module_dependency WHERE module_id = %s', [module_id])
        _logger.info('%s retired', name)
