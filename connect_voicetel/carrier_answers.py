# -*- coding: utf-8 -*-
"""What VoiceTel says about the carrier steps it does not take."""

PROVIDER = 'voicetel'
LABEL = 'VoiceTel'

ANSWERS = {
    'hangup': ('not_needed', 'The browser holds the call itself and ends it.'),
    'supervise_whisper': (
        'cannot', 'VoiceTel can mute or hold a person in a room and publishes no way to let only '
                  'one person hear another. Ask VoiceTel before building anything.'),
    'originate_callback': (
        'build', 'A call we place can run our own program, so it can speak the PIN. Then prove it '
                 'on a live call.', 'small'),
    'campaign_originate': (
        'build', 'The same outbound call, running the campaign\'s program. Prove it on a few '
                 'contacts first.', 'medium'),
    'campaign_gather': (
        'build', 'Key presses already work on live calls; they come with the campaign\'s own call.',
        'small'),
    'park_call': (
        'build', 'Move the caller into a waiting line named after the slot and play the hold there.',
        'medium'),
    'retrieve_call': (
        'build', 'Ring the person who picks up into the waiting line of that slot.', 'medium'),
    'end_leg': (
        'build', 'The code that stops a queue ringing already ends a call, ringing or answered. '
                 'Give it this step and prove it on a live call.', 'small'),
    'amd': (
        'build', 'VoiceTel reports who answered when a call asks for it. Ask for it on calls we '
                 'place and read the answer.', 'small'),
    'chat': (
        'build', 'Texts go both ways today. An incoming text has to become work in a queue, and '
                 'the agent\'s reply has to go back.', 'large'),
    'add_participant': (
        'build', 'Move the other person into a room, bring the user back in, then call the third '
                 'person into it.', 'medium'),
    'recording_pause': (
        'build', 'VoiceTel publishes no pause. Ask for the paused state on a live call, and if it is '
                 'refused, stop the recording and start a new one.', 'small'),
    'recording_resume': ('build', 'Goes with pause.', 'small'),
}
