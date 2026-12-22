"""Reset a stored health state the plan no longer has.

A plan checked while the Connect licence was ending or lapsed holds one of the two retired states.
It reads as not checked until the next health check, which is within the quarter hour.
"""
import logging

_logger = logging.getLogger(__name__)

RETIRED_STATES = ('licence_soon', 'licence_lapsed')


def migrate(cr, version):
    if not version:
        return
    cr.execute(
        "UPDATE connect_apidaze_config SET health_state = 'unknown' WHERE health_state IN %s",
        [RETIRED_STATES],
    )
    _logger.info('%s plans moved off a retired health state', cr.rowcount)
