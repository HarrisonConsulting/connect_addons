"""Which step of a callflow comes next. Pure functions, no Odoo and no carrier.

Where a call stands is kept on Connect's own row. A script fetch can say how the last dial
went, and nothing in a fetch can name a step, so all it can do is ask for the next one.
"""
from collections import namedtuple

# What a dial reports when nobody took it. Any other word, or none, ends the call there.
FALL_THROUGH = frozenset({'NO_ANSWER', 'BUSY'})

# One step, as it can run now. No phones, no browser seats and no message means it cannot, and the call
# passes it by. PEOPLE and ENDPOINT are only ever on the path the step takes: BROWSERS holds the endpoint
# ids of the browser seats it rings, and is empty when SIP phones are rung instead.
Stage = namedtuple(
    'Stage', 'phones people endpoint ring forward voicemail browsers',
    defaults=((), None, None, 0, None, False, ()))


def falls_through(ending):
    """Whether what a fetch says about the last dial means the next step should ring."""
    return ending in FALL_THROUGH


def next_stage(stages, after=-1):
    """The index of the first step past AFTER that can ring or take a message, or None."""
    for index in range(after + 1, len(stages)):
        if stages[index].phones or stages[index].browsers or stages[index].voicemail:
            return index
    return None


def ring_seconds(asked, limit):
    """How long a step rings: what it asks for, never past the line's ring limit."""
    return min(asked, limit) if asked and asked > 0 else limit
