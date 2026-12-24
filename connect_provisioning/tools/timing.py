"""Sourced timings, shown to people exactly as written.

Every value says what is known. Where no public source states a time the
value says so, and the plan reads "plan for days".
"""
from collections import namedtuple
from datetime import timedelta

Timing = namedtuple('Timing', ['value', 'source'])

TIMING = {
    'brand_vetting': Timing(
        '1-7 business days (Enhanced vetting 2-4 weeks)',
        'Telnyx 10DLC brand registration reference, vetting section'),
    'campaign_review': Timing(
        'not stated by any public source; plan for days',
        'Checked against the public Telnyx, Twilio and VoiceTel registration pages'),
    'carrier_enablement': Timing(
        'T-Mobile up to 24 h, AT&T and Verizon 1-3 business days, US Cellular 3-5 business days, after the campaign is approved',
        'Carrier timelines published in the 10DLC registration guides'),
    'order_voicetel': Timing(
        'immediate; charged to your balance',
        'VoiceTel API v2.2, number orders'),
    'order_apidaze': Timing(
        'immediate; first available number',
        'APIdaze number purchase'),
    'packet': Timing(
        'depends on your provider of record; plan for days',
        'Registration is done in the provider portal by a person'),
}

# The longest the poll cron waits between two looks at one carrier object.
MAX_POLL_HOURS = 24

# How long a carrier replays its stored answer for a repeated request key; after it the same key is a new call.
REPLAY_WINDOW = timedelta(hours=24)


def poll_delay(poll_count):
    """Wait 2**poll_count hours between polls, never more than a day."""
    return timedelta(hours=min(2 ** max(poll_count, 0), MAX_POLL_HOURS))


def timing_lines(carrier, action):
    """The (label, Timing) pairs that apply to one carrier step."""
    if action == 'order':
        key = 'order_%s' % carrier
        return [('Order', TIMING[key])] if key in TIMING else []
    if action in ('brand_submit', 'brand_register'):
        return [('Brand vetting', TIMING['brand_vetting'])]
    if action in ('campaign_submit', 'campaign_register'):
        return [('Campaign review', TIMING['campaign_review'])]
    if action in ('attach', 'detach'):
        return [('Carrier enablement', TIMING['carrier_enablement'])]
    if action == 'packet':
        return [('Provider of record', TIMING['packet'])]
    return []


def timing_note(carrier, action):
    return '; '.join('%s: %s' % (label, t.value) for label, t in timing_lines(carrier, action))
