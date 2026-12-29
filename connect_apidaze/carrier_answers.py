# -*- coding: utf-8 -*-
"""What APIdaze says about the carrier steps it does not take."""

PROVIDER = 'apidaze'
LABEL = 'APIdaze'

QUEUES = (
    'build', 'No queues yet. Its scripts can hold callers in a room and ring several agents. It '
             'publishes no message when someone joins or leaves a room, which our queue listens for: '
             'settle that first.', 'large')

ANSWERS = {
    'forward': (
        'build', 'A live call can be sent back to our script, and the script can call the new '
                 'number.', 'small'),
    'hold': (
        'build', 'It publishes no hold. It can play music to one person in place of the call: check '
                 'on a live call that they stop hearing the user.', 'small'),
    'resume': ('build', 'Stop the music.', 'small'),
    'attended_start': ('build', 'Goes with hold.', 'small'),
    'attended_complete': ('build', 'Send the held caller to the new number, the way forward does.', 'small'),
    'attended_cancel': ('build', 'Goes with resume.', 'small'),
    'add_participant': (
        'build', 'Send both people into a named room, then call the third person into it.', 'medium'),
    'recording_pause': (
        'cannot', 'It publishes how to start and stop a recording, and no way to pause one.'),
    'recording_resume': ('cannot', 'Goes with pause.'),
    'other_leg_ref': (
        'build', 'It lists the calls that belong to a call. Read one real answer first, to learn which '
                 'part names the other person\'s line.', 'small'),
    'supervise_whisper': (
        'cannot', 'It publishes listening in on a live call, and no way to speak to one person only.'),
    'amd': ('cannot', 'It publishes nothing about whether a person or a machine answered.'),
    'chat': (
        'build', 'It sends texts and passes incoming ones to our script. An incoming text has to '
                 'become work in a queue.', 'large'),
}
