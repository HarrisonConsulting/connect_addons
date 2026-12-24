import logging

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


# Map each number's free-text 10DLC use case onto the categories it covers.
# The registrar's transactional use cases cover transactional sends; any
# value not recognized becomes 'unset', which refuses marketing. Values
# already mapped are left alone, so running it again changes nothing.
TRANSACTIONAL_USE_CASES = (
    'transactional', '2fa', 'account notification', 'account notifications',
    'customer care', 'delivery notification', 'delivery notifications',
    'fraud alert messaging', 'fraud alerts', 'security alert', 'security alerts',
    'higher education', 'polling and voting', 'public service announcement',
)
MARKETING_USE_CASES = ('marketing',)
MIXED_USE_CASES = ('mixed', 'low volume mixed')
KEYS = ('unset', 'transactional', 'marketing', 'mixed')


def _map_use_cases(cr):
    cr.execute(
        """
        UPDATE connect_textable_number
           SET campaign_use_case = CASE
                   WHEN lower(btrim(campaign_use_case)) = ANY(%(transactional)s) THEN 'transactional'
                   WHEN lower(btrim(campaign_use_case)) = ANY(%(marketing)s) THEN 'marketing'
                   WHEN lower(btrim(campaign_use_case)) = ANY(%(mixed)s) THEN 'mixed'
                   ELSE 'unset'
               END
         WHERE campaign_use_case IS NULL OR NOT (campaign_use_case = ANY(%(keys)s))
        """,
        {
            'transactional': list(TRANSACTIONAL_USE_CASES),
            'marketing': list(MARKETING_USE_CASES),
            'mixed': list(MIXED_USE_CASES),
            'keys': list(KEYS),
        },
    )


def _honour_capped_stops(cr):
    """Honour the STOPs an earlier release held back past the hourly cap.

    A STOP past the cap was recorded as a capped row and left out of
    phone.blacklist. Each such STOP with no later START from the same phone
    to the same number now blacklists the phone and revokes its consent on
    that number, and the row becomes an honoured opt-out. A row that is no
    longer capped is not met again, so running this twice changes nothing.
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    Optout = env['connect.textable.optout']
    Blacklist = env['phone.blacklist']
    Consent = env['connect.contact.consent']
    for stop in Optout.search([('action', '=', 'stop'), ('capped', '=', True)], order='id'):
        if Optout.search_count([
                ('phone', '=', stop.phone), ('number_id', '=', stop.number_id.id),
                ('action', '=', 'start'), ('id', '>', stop.id)], limit=1):
            continue
        try:
            with cr.savepoint():
                already = Blacklist.search([('number', '=', stop.phone)], limit=1)
                if not already:
                    Blacklist._add(
                        [stop.phone],
                        message='%s received on Textable number %s.' % (stop.keyword, stop.number_id.name))
                stop.write({'capped': False, 'created_entry': not already})
                Consent._revoke_by_keyword(stop.number_id, stop.phone, stop.message_id, stop)
        except UserError:
            _logger.warning(
                'Textable STOP row %s not applied: the number cannot be formatted.', stop.id)


def migrate(cr, version):
    _map_use_cases(cr)
    _honour_capped_stops(cr)
