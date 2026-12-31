"""Every sentence a person reads or hears from this module, in one place. Pure: no Odoo.

Customer words never say proof, intent, qualification, DTMF, digits, evidence, fixture,
capability, carrier or bench, and never name an AI vendor or model. "Phone service" is the word
for the carrier. A test scans this file for all of them. The static text of the setup screens,
the Settings block and the plan form lives in their XML and is scanned the same way.

A number shown in any of these is its last four digits only, and a SIP address is shown whole.
"""

# The account check, one sentence for each thing it can find.
ACCOUNT_WORDS = {
    'ok': 'Your account works and calls come to this database.',
    'attention': 'Your account works, but it has no phone numbers yet. Your provider assigns them.',
    'address': ('The phone service still reaches this database, but at an older web address. Calls '
                'keep working while that address does.'),
    'credentials': "The phone service does not accept this plan's key and secret.",
    'connection': ("The phone service does not send this plan's calls to this database. Use Set up calling "
                   'to connect it.'),
    'refused': ('The phone service answered with an error, so Connect could not read this account. '
                'Try again in a few minutes, or ask your provider.'),
    'unreachable': ("Connect could not reach the phone service. Check this database's internet "
                    'connection and try again.'),
    'unclear': "The phone service's answer could not be read. Try again, or ask your provider.",
    'skipped': 'Connect did not check this account because its key and secret are not both saved.',
}

# Why calling cannot be turned on yet, in the order they are checked.
TURN_ON_WORDS = {
    'account': 'The account check did not pass just now: %(words)s',
    'phone': 'Add a SIP phone first.',
}

# Set up calling and Add a person.
NEEDS_PLAN = 'Choose your plan, or give a new one a name.'
NEEDS_BOTH = 'Enter both the key and the secret to go on.'
NEEDS_WHO = 'Say who is entering these. It is either someone at your company or your provider.'
CHECK_UNCLEAR = 'Connect could not tell how your account is. Try again, or ask your provider to check it.'
READ_FIRST = 'Press Continue first, so you can see where calls go today.'
TICK_FIRST = 'Tick the box to confirm. Nothing changes until you do.'
CONNECT_UNCONFIRMED = 'Changed, but Connect could not read it back. Press Continue to check it.'
NEEDS_CALLER = 'Choose the caller ID.'
CALLER_GONE = 'That number is not on this plan now. Choose another.'
CALLER_NOTE = 'People see %(number)s when you call.'
NEEDS_PHONE = 'Enter the SIP address of your SIP phone.'
NEEDS_THEIR_PHONE = 'Enter the SIP address of their SIP phone.'
SIP_SHAPE = 'Enter a SIP address like name@domain, without spaces or anything after a semicolon.'
CALLBACK_ADDRESS_SHAPE = ('Enter the callback address as https and a host name, such as https://voice.example.com, '
                          'with nothing after it. Or leave it empty.')
MANY_PHONES = ('That person has more than one SIP phone on this plan. '
               'Keep one and remove the others on the plan first.')
PHONE_CHANGED = 'The SIP phone or the number people see changed. Press Back and Continue again.'
PHONE_SET = 'Calls ring %(phone)s first.'
NOT_CONNECTED = 'This plan is not connected to this database any more. Go back to step 1.'
CALLING_ON = 'Calling is on. People need a line of their own: use Add a person.'
PERSON_CALLER_NOTE = 'Calls show %(number)s.'
PERSON_PHONE_SET = 'Rings %(phone)s first.'
PERSON_ADDED = '%(name)s is added. Their calls ring %(phone)s first and show %(caller)s.'

# Rules the plan and its phones keep.
ANSWER_WINDOW_SHORT = 'The answer window must be at least the ring limit.'
SEAT_TAKEN = 'That SIP phone already rings first for someone on this plan.'
NO_SEAT = ('No SIP phone or browser seat is approved to ring first for you on this line. '
           'An administrator approves one.')
MANY_SEATS = ('More than one SIP phone or browser seat is approved to ring first for you on this line. '
              'An administrator keeps one.')
ONE_SEAT = ('That person already has a SIP phone or a browser seat that rings first on this plan. '
            'Keep one and switch the other off first.')

# What a person reads in the phone panel about a call ringing in their browser.
RING_GONE = 'That call is no longer ringing for you.'
ANSWERED_ELSEWHERE = 'That call was answered somewhere else.'

# What a person reads when they are added, and when their phone panel gets them ready.
YOU_ARE_ADDED = ('You can now answer calls to %(plan)s in Connect. Open the phone panel to get ready, '
                 'then call the number ending %(number)s to try it.')
FIRST_RUN_INTRO = 'Let Connect use your microphone so you can talk on calls. Nothing is recorded.'
MIC_DENIED = ("Your browser blocked the microphone. Open this site's settings in your browser, "
              'allow the microphone, then press Try again.')
MIC_MISSING = 'Connect could not find a microphone. Plug one in, then press Try again.'
SOCKET_BLOCKED = ('Connect could not reach the phone service from this browser. '
                  'A company firewall may block it. Tell your administrator.')
READY_CALL_YOURSELF = 'Ready. Call your line from your mobile to hear it ring here: %(number)s'
FIRST_CALL_DONE = 'That was your first call here. You are set up.'
ANSWERS_ONLY_DIAL = 'Receives calls only. Choose another number to call out.'
ANSWERS_ONLY_ALONE = 'Receives calls only. Ask your administrator for a number to call out from.'

# What the administrator reads on the finished Add a person screen.
TRY_HOW = 'Ask them to call the number ending %(number)s from any phone, then press Check for a call.'
TRY_ANSWERED = 'A call rang %(name)s at %(time)s and they answered.'
TRY_REACHED_SIP = 'A call reached Connect and rang their SIP phone at %(time)s. Connect cannot tell whether they picked up.'
TRY_STILL_RINGING = 'A call is ringing them now. Press Check for a call again when it ends.'
TRY_UNANSWERED = 'A call rang them, but nobody answered. Ask them to open the phone panel and try again.'
TRY_NOT_CONFIRMED = 'A call reached Connect but the phone service did not confirm it in time. Try again.'
TRY_STORED = ('A call reached Connect at %(time)s while the phone service could not confirm it, so it rang the phones '
              'saved for this line instead. Try again.')
TRY_NOTHING = 'No call has reached Connect yet. Check the number ending %(number)s is on this plan at your phone service.'
NOT_OPENED_YET = 'They have not opened the phone panel yet.'

# Move calls out.
SWITCH_CALLING_OFF = 'Calling is not on for this plan. Finish Set up calling first.'
SWITCH_BROWSER_ONLY = 'They answer in the browser, which cannot place calls on this plan. Give them a SIP phone first.'
SWITCH_NOT_ON_PLAN = 'They are not on this plan yet. Use Add a person.'
SWITCH_BOTH_ROW = ('This line is also their line for texts, so moving it would move their texts too. '
                   'Change it on their Connect user.')
SWITCH_FAILED = 'Their calls could not be moved without changing something else, so nothing was changed.'
SWITCH_DONE = 'Calls they make now go out on %(first)s. Texts stay where they were.'
SWITCH_DONE_LOG = 'Calls out changed from %(before)s to %(after)s.'
SWITCH_PREVIEW = ('Calls out today: %(before)s. After: %(after)s. If the first cannot place a call, the next one '
                  'is used. When it is a SIP phone, it rings first and then the number.')

LEDGER_RETRIED = 'The calls that gave up will be written to the call history again within the hour.'


# What the health check tells the plan's administrator and the provider's contact, once for each change.
PROBE_WORDS = {
    'ok': 'Calls to %(plan)s are working again.',
    'route': ("Calls to %(plan)s cannot reach this database. The phone service's address for it is not "
              'answering as it should, so callers may be hung up on.'),
    'account': 'The phone service account for %(plan)s has a problem. %(detail)s',
    'address': ('The phone service still sends calls to %(plan)s to an older web address. They reach this '
                'database while that address answers. Use Set up calling to move it to the current address '
                'before the old one stops.'),
    'ledger': ('Some calls to %(plan)s could not be written to the call history after several tries and are '
               'still missing from it. Fix the cause, then press Write the waiting calls again on the plan.'),
}

# Why an update stopped rather than delete an older saved secret that may be the only copy.
RETIRED_SECRET_KEPT = ('An older saved secret (setting ending %(ending)s) belongs to no single plan and matches no '
                       'saved secret, so the update stopped to keep it. Enter it in Settings on its plan, delete '
                       'that setting, and update again.')
