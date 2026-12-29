"""Remove the system parameters that hold one value for settings each company has its own.

Every company keeps the value stored for it. The value of the parameter goes to none.
"""
import logging

_logger = logging.getLogger(__name__)

KEYS = ('connect.twilio_wa_locations', 'connect.twilio_sms_policy', 'connect.twilio_rcs_typing')


def migrate(cr, version):
    cr.execute('DELETE FROM ir_config_parameter WHERE key IN %s RETURNING key', [KEYS])
    removed = sorted(key for [key] in cr.fetchall())
    if removed:
        _logger.info('Removed system parameters of per-company settings: %s', ', '.join(removed))
