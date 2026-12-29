# -*- coding: utf-8 -*-
"""What FreeSWITCH says about the carrier steps it does not take."""

PROVIDER = 'freeswitch'
LABEL = 'FreeSWITCH'

QUEUES = (
    'build', 'It can hold, ring and join callers in its own rooms. It must first tell Odoo what '
             'happens on a live call and take its call programs from Odoo.', 'large')

ANSWERS = {
    'phone_line': (
        'build', 'It has a phone of its own, and recording works there. The other buttons below need '
                 'its lines in the shared phone first.', 'medium'),
    'amd': (
        'cannot', 'It hears the beep of an answering machine. On its own it cannot say that a person '
                  'answered: that takes an add-on.'),
    'chat': (
        'build', 'It carries messages between its own phones only. Texts from outside need a '
                 'messaging carrier.', 'large'),
    'park_call': (
        'build', 'It parks calls on a list of its own. Move the caller into the shared slot '
                 'instead and retire that list.', 'medium'),
    'retrieve_call': ('build', 'Ring the person who picks up into the shared slot\'s room.', 'small'),
    'end_leg': ('build', 'The switch can hang up any line it holds.', 'small'),
    'hold': ('build', 'The switch can hold the other person\'s line.', 'small'),
    'resume': ('build', 'Goes with hold.', 'small'),
    'attended_start': ('build', 'Hold the caller and remember who is being asked.', 'medium'),
    'attended_complete': ('build', 'The switch can join the held caller to the new person.', 'medium'),
    'attended_cancel': ('build', 'End the new call and take the caller off hold.', 'small'),
    'add_participant': (
        'build', 'Move both people into a room, then call the third person into it.', 'medium'),
    'forward': ('build', 'The switch can send the other person\'s line to a number.', 'small'),
    'recording_pause': ('build', 'The switch can write silence while paused.', 'small'),
    'recording_resume': ('build', 'Goes with pause.', 'small'),
    'hangup': ('not_needed', 'Its own browser phone ends the call.'),
    'other_leg_ref': (
        'build', 'Odoo has no record of a live call here, so ask the switch which line is on the '
                 'other side.', 'small'),
}
