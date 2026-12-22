"""Which numbers a line may ring, and how many calls it may place. Pure functions, no Odoo.

Everything a person can change has its starting value here. The number lists are general
telephony knowledge, not anything read from the carrier.
"""
import re

from .client import ProviderError, number

NORTH_AMERICA = 'north_america'
ANYWHERE = 'anywhere'

DEFAULT_RING = 30
DEFAULT_ANSWER_WINDOW = 60
# Low on purpose: an administrator raises it.
DEFAULT_TALK = 60
DEFAULT_CALLS_PER_USER_HOUR = 60
DEFAULT_CALLS_PER_CONFIG_DAY = 1000

EMERGENCY = 'Emergency and service numbers are not available on this line. Use your phone.'
SHORT = ('That number is too short to call on this line. Enter the whole number with its '
         'country code. For an emergency, use your phone.')
NOT_A_NUMBER = ('That is not a number this line can call. Enter the whole number with its '
                'country code, like +1 312 555 0123.')
PREMIUM = 'Numbers that charge the caller, such as 900 and 976, are not available on this line.'
HIGH_COST = 'Calls to that area code can cost far more than a normal call, so they are not available on this line.'
OUTSIDE_SCOPE = 'This line calls North America only. An administrator can change that.'
OWN_NUMBER = 'That number belongs to you or to this line, so this line cannot call it.'
USER_CAP = 'You have placed the most calls allowed in an hour. Try again later.'
CONFIG_CAP = ('This line has placed the most calls allowed in a day. Try again later, '
              'or ask an administrator.')

# Dialed bare, these reach emergency or service desks somewhere. 933 is the US emergency test line.
_SERVICE_DIGITS = re.compile(r'1?[2-9]11|112|999|000|1?933')
_SERVICE_NPA = re.compile(r'1[2-9]11\d*')
_NANP = re.compile(r'1[2-9]\d{2}[2-9]\d{6}')
_N11 = re.compile(r'[2-9]11')
_PREMIUM_NPA = frozenset({'900', '976'})
_PREMIUM_EXCHANGE = frozenset({'976'})
# Dial plan members that are separate countries, billed as international by most carriers.
# US territories are not on this list: carrier question 3 settles whether any should be.
HIGH_COST_NPA = frozenset({
    '242', '246', '264', '268', '284', '345', '441', '473', '649', '658', '664',
    '721', '758', '767', '784', '809', '829', '849', '868', '869', '876'})


def format_refusal(destination):
    """Why this is not a whole number at all, whatever the line. None when it is one.

    A person reaches this with anything typed on a keypad, so an emergency number is
    told apart from a merely short one before any line or setting is looked at.
    """
    digits = re.sub(r'\D', '', destination) if isinstance(destination, str) else ''
    if not digits:
        return NOT_A_NUMBER
    if _SERVICE_DIGITS.fullmatch(digits) or _SERVICE_NPA.fullmatch(digits):
        return EMERGENCY
    if len(digits) < 8:
        return SHORT
    try:
        number(destination)
    except ProviderError:
        return NOT_A_NUMBER
    return None


def refusal(destination, scope=NORTH_AMERICA, own=()):
    """The words that refuse this number, or None when this line may call it.

    A +1 number passes the North America rules under every scope, so no scope reaches
    a 900 number or a high-cost area code.
    """
    words = format_refusal(destination)
    if words:
        return words
    digits = destination[1:]
    if digits.startswith('1'):
        if not _NANP.fullmatch(digits):
            return NOT_A_NUMBER
        area, exchange = digits[1:4], digits[4:7]
        if _N11.fullmatch(exchange):
            return EMERGENCY
        if area in _PREMIUM_NPA or exchange in _PREMIUM_EXCHANGE:
            return PREMIUM
        if area in HIGH_COST_NPA:
            return HIGH_COST
    elif scope != ANYWHERE:
        return OUTSIDE_SCOPE
    if destination in own:
        return OWN_NUMBER
    return None


def cap_refusal(user_calls, user_cap, config_calls, config_cap):
    """The words that refuse one more call, given the calls already counted."""
    if user_calls >= user_cap:
        return USER_CAP
    if config_calls >= config_cap:
        return CONFIG_CAP
    return None


def effective_talk(talk_limit, core_limit=None):
    """The smaller of this line's talk limit and core's call limit, when core's is set.

    Core's value is a stored parameter, so anything that is not a positive whole
    number counts as not set.
    """
    try:
        core = int(core_limit)
    except (TypeError, ValueError):
        core = 0
    return min(talk_limit, core) if core > 0 else talk_limit
