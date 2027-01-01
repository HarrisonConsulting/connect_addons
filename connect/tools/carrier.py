# -*- coding: utf-8 -*-
"""Carrier-neutral call programs and events.

A program is a tuple of verbs that core builds and a carrier renders into its
own markup. An event is what a carrier's webhook says happened, normalised so
the queue and campaign engines read every carrier the same way.
"""

from dataclasses import dataclass, field

# What a leg ended as, whatever the carrier calls it.
OUTCOMES = ('answered', 'completed', 'busy', 'no_answer', 'failed', 'canceled')

# The outcomes after which the leg is gone.
ENDED = frozenset(('completed', 'busy', 'no_answer', 'failed', 'canceled'))

# Who answered an originated leg.
ANSWERED_BY = ('human', 'machine', 'unknown')

EVENT_KINDS = (
    'inbound', 'caller_left', 'caller_status',
    'agent_answered', 'agent_leg_ended',
    'room_started', 'room_ended', 'participant_joined', 'participant_left',
    'supervisor_left', 'gather_result', 'recording_ready', 'amd_result',
    'callback_status', 'callout_status', 'callout_action',
)


@dataclass(frozen=True)
class Say:
    text: str
    voice: str = None
    lang: str = None


@dataclass(frozen=True)
class Play:
    url: str


@dataclass(frozen=True)
class Pause:
    seconds: int = 1


@dataclass(frozen=True)
class Gather:
    """Collect digits, or also words with `speech`; `prompts` play while the carrier listens."""
    event: str
    digits: int = 1
    timeout: int = 5
    prompts: tuple = ()
    speech: bool = False


@dataclass(frozen=True)
class Record:
    event: str
    max_seconds: int = 120


@dataclass(frozen=True)
class Park:
    """Hold the leg in a room until an agent joins it."""
    room: str
    wait_event: str = None
    end_on_exit: bool = True
    record: bool = False


@dataclass(frozen=True)
class Dial:
    targets: tuple
    timeout: int = 60
    caller_id: str = None
    record: bool = False
    on_answer: str = None
    on_end: str = None


@dataclass(frozen=True)
class Redirect:
    """Ask for the next document: at the `event` webhook, or, when `event`
    is None, the same document again."""
    event: str = None


@dataclass(frozen=True)
class Leave:
    pass


@dataclass(frozen=True)
class Hangup:
    pass


VERBS = (Say, Play, Pause, Gather, Record, Park, Dial, Redirect, Leave, Hangup)


@dataclass(frozen=True)
class CarrierEvent:
    """What happened, on which leg and in which room.

    `room_ref` is the carrier's own reference for the room and `room_name`
    the name core gave it (connect.task.conference_name). `caller` is the
    number or address the call came from.
    """
    kind: str
    leg_ref: str = None
    parent_ref: str = None
    room_ref: str = None
    room_name: str = None
    caller: str = None
    outcome: str = None
    digits: str = None
    answered_by: str = None
    params: dict = field(default_factory=dict, compare=False, hash=False)

    def __post_init__(self):
        if self.kind not in EVENT_KINDS:
            raise ValueError('Unknown carrier event kind: %s' % self.kind)
        if self.outcome is not None and self.outcome not in OUTCOMES:
            raise ValueError('Unknown call outcome: %s' % self.outcome)
        if self.answered_by is not None and self.answered_by not in ANSWERED_BY:
            raise ValueError('Unknown answerer: %s' % self.answered_by)

    @property
    def ended(self):
        return self.outcome in ENDED
