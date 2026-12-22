from ..tools import log_redaction

# Odoo's own log lines would otherwise carry the script route's bearer and query, and credentials.
log_redaction.install()

from . import ledger_retry  # noqa: E402
from . import config, intent, number, callflow, inbound, join, settings, ledger, user, channel  # noqa: E402
from . import provider, res_config_settings  # noqa: E402
from . import recording, call  # noqa: E402
from . import display  # noqa: E402
