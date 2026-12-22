# -*- coding: utf-8 -*-
"""Mark connect_enqueue uninstalled: connect now holds everything it held.

A module that still depends on it keeps it installed, so that module goes on
loading; it retires on the update after that dependency is dropped.
"""

import logging

_logger = logging.getLogger(__name__)

MODULE = 'connect_enqueue'
RETIRED = ('connect_enqueue', 'connect_callout')


def migrate(cr, version):
    cr.execute(
        """
        SELECT m.name
          FROM ir_module_module m
          JOIN ir_module_module_dependency d ON d.module_id = m.id
         WHERE d.name = %s
           AND m.name NOT IN %s
           AND m.state IN ('installed', 'to upgrade', 'to install')
        """, [MODULE, RETIRED])
    dependents = [name for (name,) in cr.fetchall()]
    if dependents:
        _logger.info('%s stays installed while %s depend on it', MODULE, ', '.join(dependents))
        return
    cr.execute(
        "UPDATE ir_module_module SET state = 'uninstalled', latest_version = NULL WHERE name = %s",
        [MODULE])
    _logger.info('%s retired', MODULE)
