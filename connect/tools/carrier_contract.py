# -*- coding: utf-8 -*-
"""The steps a phone carrier answers for.

One row per step core asks a carrier to take. The capability tuples on
connect.carrier and connect.channel, the conformance tests and the carrier
matrix all read this table, so a step added here shows up as a gap in every
carrier that has not answered it.

A carrier takes a step by having the method `method_name` names. It takes a
feature by listing it in `_carrier_features_<provider>`, and the phone line by
registering a browser transport. It answers every other step in
`carrier_answers.py` at the root of its module.

Nothing here imports Odoo, so the table can be read as it is.
"""

from typing import NamedTuple

# What a person does, in the order the matrix shows it.
GROUPS = (
    ('hangup', 'Hang up'),
    ('hold', 'Put a caller on hold'),
    ('forward', 'Pass a call on'),
    ('attended', 'Speak first, then pass it on'),
    ('add', 'Bring someone else in'),
    ('record', 'Record from the phone'),
    ('park', 'Park a call'),
    ('base', 'Groundwork'),
    ('wait', 'Hold callers in a queue'),
    ('ring', 'Ring agents for a queue'),
    ('supervise', 'Listen in, coach, join'),
    ('callback', 'Call the person back'),
    ('campaign', 'Run a calling campaign'),
    ('text', 'Take texts and chats in a queue'),
)

# How a carrier answers a step it does not take.
#   build        nothing stands in the way; the reason says how
#   cannot       the carrier publishes no way to do it
#   not_needed   the call works without it on this carrier
#   not_studied  nobody has looked yet
STATES = ('build', 'cannot', 'not_needed', 'not_studied')

# How much work a `build` answer is.
SIZES = ('small', 'medium', 'large')


class Step(NamedTuple):
    """`args` is the carrier method's parameters after self. `entry` is the
    core method that asks for the step, as `<model or controller>.<method>`,
    and `sign` what that method reads when it is not the step's own name.
    `needs` names the module `entry` lives in when that is not connect.
    `offered` is False for a step the phone never asks about before it shows
    a button."""
    name: str
    kind: str
    group: str
    label: str
    meaning: str
    args: str
    returns: str
    entry: str
    sign: str = ''
    needs: str = 'connect'
    offered: bool = True


STEPS = (
    # Every queue carrier has these four, so they are not capabilities.
    Step('verify', 'required', 'base', 'Check who is calling us',
         'Whether a webhook request really comes from the carrier; refuses when in doubt.',
         'httprequest', 'bool', 'connect.carrier.carrier_verify'),
    Step('event', 'required', 'base', 'Read what happened',
         'A webhook as a CarrierEvent; `kind` names the event when the route already says it.',
         'params, kind=None', 'CarrierEvent', 'connect.carrier.carrier_event'),
    Step('render', 'required', 'base', 'Tell the call what to do',
         'A call program in the carrier\'s own markup.',
         'program', '(body, mimetype)', 'connect.carrier.carrier_render'),
    Step('agent_targets', 'required', 'base', 'Find an agent\'s phones',
         'The endpoints an agent answers on, the preferred one first.',
         'connect_user', 'sequence of endpoints', 'connect.carrier.carrier_agent_targets'),

    # Methods the queue and campaign engines call.
    Step('hold_loop', 'action', 'wait', 'Play the hold',
         'The hold program core built for `decision`, adapted to the carrier.',
         'task, decision, program, params', 'program', 'connect.queue.on_hold'),
    Step('offer_leg', 'action', 'ring', 'Ring the agent',
         'Rings the reservation\'s agent into the caller\'s room.',
         'reservation', 'the new leg, or False', 'connect.channel.handler.voice.offer'),
    Step('cancel_leg', 'action', 'ring', 'Stop ringing',
         'Ends the live legs in `channels`, ringing or answered.',
         'reservation, channels', 'nothing', 'connect.task.reservation._cancel_dial_legs'),
    Step('bridge_winner', 'action', 'ring', 'Connect who answered first',
         'Makes the winning agent\'s leg heard in the room.',
         'task, leg_ref, room_ref', 'nothing', 'connect.task._on_agent_joined'),
    Step('drop_loser', 'action', 'ring', 'Drop the others',
         'Takes a late agent\'s leg out of the room and leaves the room open.',
         'task, leg_ref, room_ref', 'nothing', 'connect.task._on_agent_joined'),
    Step('redirect_leg', 'action', 'wait', 'Move the caller on',
         'Moves the caller\'s leg out of the room onto `program`. False when the carrier refused, '
         'None when its answer is unknown and the move may have taken effect.',
         'task, purpose, program', 'True, False or None', 'connect.task._overflow'),
    Step('leg_state', 'action', 'wait', 'Ask if the caller is still there',
         'What leg `leg_ref` ended as, or None while it is live.',
         'leg_ref', 'outcome or None', 'connect.task._caller_leg_ended'),
    Step('supervise_listen', 'action', 'supervise', 'Listen in',
         'Joins the supervisor to the room, muted.',
         'task, supervisor', 'leg reference', 'connect.channel.handler.voice._add_participant'),
    Step('supervise_whisper', 'action', 'supervise', 'Coach the agent',
         'Joins the supervisor so that only the agent hears them.',
         'task, supervisor', 'leg reference', 'connect.channel.handler.voice._add_participant'),
    Step('supervise_barge', 'action', 'supervise', 'Join the call',
         'Joins the supervisor so that everyone hears them.',
         'task, supervisor', 'leg reference', 'connect.channel.handler.voice._add_participant'),
    Step('unsupervise', 'action', 'supervise', 'Leave the call',
         'Takes the supervisor\'s leg out of the room.',
         'task, leg_ref', 'nothing', 'ConnectSupervisorController._rollback_participant'),
    Step('originate_callback', 'action', 'callback', 'Call the person back',
         'Places the callback call that speaks the caller\'s PIN.',
         'task', 'bool', 'connect.task._deliver_callback_pin'),
    Step('campaign_originate', 'action', 'campaign', 'Call a contact',
         'Places a campaign\'s call to `contact`; False leaves the reason on the contact.',
         'callout, contact', 'bool', 'connect.callout.originate_call'),
    Step('park_call', 'action', 'park', 'Park the caller',
         'Moves leg `leg_ref` into the slot\'s room with its hold music; the softphone ends '
         'the parking agent\'s own leg.',
         'slot, leg_ref', 'nothing', 'connect.park_slot.park_call', needs='connect_pbx'),
    Step('retrieve_call', 'action', 'park', 'Pick the caller up',
         'Rings `connect_user` into the slot\'s room.',
         'slot, connect_user, caller_id, announce=None', 'leg reference',
         'connect.park_slot.unpark_call', needs='connect_pbx'),
    Step('end_leg', 'action', 'park', 'Stop ringing the person picking up',
         'Ends leg `leg_ref`, ringing or answered.',
         'leg_ref', 'nothing', 'connect.park_slot._end_retrieve_leg', needs='connect_pbx'),

    # What a carrier's programs and transport carry rather than methods.
    Step('park', 'feature', 'wait', 'Hold in a room',
         'The Park verb holds a leg in a room until an agent joins it.',
         '', '', 'connect.queue.admit', sign='Park'),
    Step('gather', 'feature', 'wait', 'Hear key presses',
         'The Gather verb collects digits.',
         '', '', 'connect.queue._redirect_program', sign='Gather'),
    Step('voicemail', 'feature', 'wait', 'Take a voicemail',
         'The Record verb files a message.',
         '', '', 'connect.queue._redirect_program', sign='Record'),
    Step('record_bridge', 'feature', 'wait', 'Record the call',
         'A call that is set to be recorded is recorded once it is answered.',
         '', '', 'connect.settings.calls_are_recorded', sign='record_all_calls'),
    Step('amd', 'feature', 'callback', 'Tell a person from a machine',
         'A call we place reports whether a person or a machine answered.',
         '', '', 'connect.task._on_callback_answered', sign='answered_by'),
    Step('chat', 'feature', 'text', 'Take texts and chats',
         'Text conversations reach the queue and an agent\'s reply goes back.',
         '', '', 'connect.dispatcher._get_handler', sign='_get_provider'),
    Step('campaign_gather', 'feature', 'campaign', 'Hear the contact\'s choice',
         'A campaign call collects a key press and acts on it.',
         '', '', 'connect.callout_contact._record_opt_out', sign='_record_do_not_call'),

    # The browser code that carries a line, registered under the provider in
    # the `connect.telephony_transports` registry.
    Step('phone_line', 'transport', 'base', 'Show its lines in the phone',
         'A browser transport connects the shared phone to the carrier.',
         '', '', 'connect.user.get_phone_lines', sign='_get_phone_provider'),

    # What a person presses on the phone. `payload` names the provider and
    # the user's own leg.
    Step('hold', 'softphone', 'hold', 'Hold', 'Puts the other party on hold.',
         'payload', 'result', 'connect.channel.hold_softphone_call'),
    Step('resume', 'softphone', 'hold', 'Take off hold', 'Takes the other party off hold.',
         'payload', 'result', 'connect.channel.resume_softphone_call'),
    Step('attended_start', 'softphone', 'attended', 'Hold and speak first',
         'Holds the caller while the user speaks with someone else.',
         'payload', 'result', 'connect.channel.attended_transfer_softphone_call'),
    Step('attended_complete', 'softphone', 'attended', 'Connect them',
         'Connects the caller to `payload[\'number\']` and drops the user out.',
         'payload', 'result', 'connect.channel.attended_transfer_softphone_call'),
    Step('attended_cancel', 'softphone', 'attended', 'Go back to the caller',
         'Takes the caller off hold again.',
         'payload', 'result', 'connect.channel.attended_transfer_softphone_call'),
    Step('add_participant', 'softphone', 'add', 'Add a person',
         'Brings `payload[\'number\']` into the call.',
         'payload', 'result', 'connect.channel.add_softphone_participant'),
    Step('forward', 'softphone', 'forward', 'Forward',
         'Sends the other party to `payload[\'number\']` and drops the user out.',
         'payload', 'result', 'connect.channel.forward_softphone_call'),
    Step('recording_state', 'softphone', 'record', 'Show if it records',
         'Whether the call is being recorded now.',
         'payload', 'recording payload', 'connect.channel.get_softphone_recording_state'),
    Step('recording_start', 'softphone', 'record', 'Start recording',
         'Starts a recording of the live call.',
         'payload', 'recording payload', 'connect.channel.start_softphone_recording'),
    Step('recording_pause', 'softphone', 'record', 'Pause recording', 'Pauses the recording.',
         'payload', 'recording payload', 'connect.channel.pause_softphone_recording'),
    Step('recording_resume', 'softphone', 'record', 'Resume recording', 'Resumes a paused recording.',
         'payload', 'recording payload', 'connect.channel.resume_softphone_recording'),
    Step('recording_stop', 'softphone', 'record', 'Stop recording', 'Stops the recording for good.',
         'payload', 'recording payload', 'connect.channel.stop_softphone_recording'),
    Step('hangup', 'softphone', 'hangup', 'Hang up',
         'Ends a call the server placed for the user.',
         'payload', 'result', 'connect.channel.hangup_softphone_call', offered=False),
    Step('other_leg_ref', 'softphone', 'base', 'Find the other person\'s line',
         'The carrier\'s reference for the other party; core reads the call record without it.',
         'leg', 'leg reference', 'connect.channel._softphone_other_leg_ref', offered=False),
)

BY_NAME = {step.name: step for step in STEPS}


def step_names(kind, group=None):
    """The names of the offered steps of `kind`, in table order."""
    return tuple(step.name for step in STEPS
                 if step.kind == kind and step.offered and group in (None, step.group))


def method_name(name, provider):
    """The method by which `provider` takes step `name`."""
    prefix = 'softphone' if BY_NAME[name].kind == 'softphone' else 'carrier'
    return '_{}_{}_{}'.format(prefix, name, provider)


def parameters(step):
    """((name, optional), ...) of the carrier's method after self."""
    parts = (part.strip() for part in step.args.split(','))
    return tuple((part.partition('=')[0], '=' in part) for part in parts if part)
