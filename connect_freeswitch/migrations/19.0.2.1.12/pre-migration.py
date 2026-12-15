"""Make the stock FreeSWITCH templates updatable again.

An interim fix may have flagged the template xmlids noupdate. The module now
keeps customized content itself, so clear the flag. A no-op otherwise.
"""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    try:
        with cr.savepoint():
            cr.execute("""
                UPDATE ir_model_data SET noupdate = false
                 WHERE module = 'connect_freeswitch'
                   AND model = 'connect.freeswitch.template'
                   AND noupdate IS TRUE
            """)
    except Exception:
        _logger.exception("Could not clear noupdate on FreeSWITCH templates")
