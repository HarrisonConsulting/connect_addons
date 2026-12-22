"""What the setup screens' tests share: the account check, stood in for, and a scan for whole numbers.

Nothing here rings a phone or asks the phone service anything.
"""
import re
from unittest.mock import patch

from ..tools import words


def stand_in_for_the_account_check(case, state='ok'):
    """The account check says whatever case.check_state says. Nothing is asked of anyone."""
    case.check_state = state
    case.checks = []
    Config = type(case.env['connect.apidaze.config'])

    def check(config):
        case.checks.append(case.check_state)
        return case.check_state, words.ACCOUNT_WORDS[case.check_state]

    patcher = patch.object(Config, '_check_account', check)
    patcher.start()
    case.addCleanup(patcher.stop)


def whole_numbers(text):
    """Every run of five or more digits in TEXT that is not part of a 64-character digest."""
    return re.findall(r'\d{5,}', re.sub(r'[0-9a-f]{64}', '', text or ''))
