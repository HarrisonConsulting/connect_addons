"""Masking for personal data. Pure."""
import re


def last4(value):
    """A phone number as its last four digits, or an empty string."""
    digits = re.sub(r'\D', '', value) if isinstance(value, str) else ''
    if not digits:
        return ''
    return '•••• ' + digits[-4:] if len(digits) > 4 else '••••'


def sip_shown(address):
    """A SIP address as it is shown: whole, unless its user part is a phone number, which shows as its last four digits."""
    if not isinstance(address, str):
        return address
    user, at, domain = address.partition('@')
    return last4(user) + at + domain if at and re.fullmatch(r'\+?[0-9]{7,}', user) else address
