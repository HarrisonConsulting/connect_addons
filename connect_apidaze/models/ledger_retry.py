import logging
from datetime import timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

# A call the history refuses is handed to the replay and tried this many times, waiting twice as long after each failure.
LEDGER_ATTEMPTS = 6
LEDGER_BACKOFF = timedelta(minutes=15)


class LedgerRetry(models.AbstractModel):
    _name = 'connect.apidaze.ledger.retry'
    _description = 'A call the call history may refuse, retried a bounded number of times'

    ledger_attempts = fields.Integer(
        default=0, readonly=True, copy=False,
        help='How many times writing this call to the call history failed.')
    ledger_retry_at = fields.Datetime(
        readonly=True, copy=False,
        help='Not before this moment is the call written to the call history again.')
    ledger_stuck = fields.Boolean(
        default=False, readonly=True, copy=False, index=True,
        help='Whether writing this call to the call history failed so often that it was given up. '
             'The plan says so until an administrator presses Write the waiting calls again.')

    @api.model
    def _ledger_ready(self):
        """The part of a retry's domain that leaves out a call waiting out its backoff and one given up."""
        return [('ledger_stuck', '=', False),
                '|', ('ledger_retry_at', '=', False), ('ledger_retry_at', '<=', fields.Datetime.now())]

    @api.model
    def _ledger_failed(self, rec_id):
        """Count one failed write in a commit of its own and hand the call to the replay, which gives it up at the last one.

        The replay writes a waiting call of any age, so a call that fails is never left to age out of the poller.
        """
        def count(env):
            rec = env[self._name]._row(rec_id)
            attempts = rec.ledger_attempts + 1
            rec.write({
                'ledger_waiting': True,
                'ledger_attempts': attempts,
                'ledger_retry_at': fields.Datetime.now() + LEDGER_BACKOFF * 2 ** (attempts - 1),
                'ledger_stuck': attempts >= LEDGER_ATTEMPTS})
        try:
            self.env['connect.apidaze.intent']._transaction(count)
        except Exception as exc:
            _logger.warning('APIdaze call %s failure not counted: %s', rec_id, type(exc).__name__)
