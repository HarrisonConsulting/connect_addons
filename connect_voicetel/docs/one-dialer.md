# One dialer

VoiceTel is a line on the one Connect phone panel. The separate VoiceTel panel is
gone. This supersedes ADR-040 on the ng line, which concluded that the dialers could
not be merged: the founder's goal is one dialer, and the panel now takes lines from
any provider through `connect.telephony_transports`. ng is not pushed from here, so
this note is the record.

## What changed

- `static/src/transports/voicetel_transport.js` is the `voicetel` transport, over the
  same JsSIP library.
- `connect.user.get_client_token` gives a VoiceTel line its sign-in, and only to its
  owner. `res.users.get_voicetel_sip_user_config` and
  `connect.settings.voicetel_get_phone_settings` are removed.
- Hold is real. The panel asks the server, then calls `call.hold`, which is a re-INVITE
  on the person's own dialog. If the audio did not move, the panel says the hold failed.
- A new call carries the VoiceTel tool, so the call widget knows the line.
- Recording from the panel follows the company's panel recording setting and nothing
  else. It is off until someone turns it on.

## What upgrading does

The old panel loaded from the SIP setup alone. The core panel loads from assignment
rows, so migration 19.0.4.2.0 adds them for each person with a VoiceTel SIP setup:

- It creates the VoiceTel tool only if someone needs it and none exists.
- A person's current voice and message providers become explicit rows first, if they
  have none.
- The VoiceTel row goes last, at the highest sequence plus 10, so what they call and
  text with today stays first.
- It never writes `originate_provider` or `message_provider`, rewrites no row, and
  creates no callflow row. Running it again changes nothing.
- If a row would change what the person calls or texts with, that person gets no row
  and the log has a warning saying why, for example:
  `connect.user 12 gets no VoiceTel line: it would change their voice provider from
  False to voicetel`.

A row alone does not make a line. The person also needs the browser phone enabled on
their Connect user and the global Browser Phone switch on.

## A click on a phone field

The old panel's patch on the phone field is gone with the panel. A click goes the way
core sends it for every provider: dial in this browser if the line in use works from
the browser, or ask the server if it does not. With no phone on the page, it is a
plain `tel:` link.

## Not proven yet

Nothing in this repository has been heard. No test registers with a carrier or carries
audio, so these are checks by ear before release:

- an inbound call rings, answers and has audio both ways;
- an outbound call has audio both ways;
- hold and resume actually move the audio, and whether the carrier honours them;
- forward moves the other party;
- whether the SIP Call-ID equals the channel's sid. If it does not, the server uses the
  person's newest live leg, and refuses a transfer when they have two up;
- decline with a second tab open;
- recording, if the setting is approved.
