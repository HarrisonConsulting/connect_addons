# Queues on VoiceTel: the live proof

A VoiceTel number can send its callers to a Connect queue. The caller holds in
a VoiceML conference named for the task, each offered agent is rung into that
room by a REST call, the first agent to join wins, and the others are removed.
The queue decides everything; VoiceTel only renders the queue's programs and
moves legs.

What VoiceTel has not yet done on a live call stays off. `VOICETEL_PROVEN` in
`models/carrier.py` lists what is offered. Until `park` and `offer_leg` are in
it, a VoiceTel number routed to a queue answers "this line cannot take queued
calls right now" and creates no task.

## Running the proof

Use a scratch database, never production, with this account's own test DID and
two agent seats whose VoiceTel SIP phones are registered.

1. Set the system parameter `connect_voicetel.carrier_proving` to
   `park,hold_loop,offer_leg,cancel_leg,bridge_winner,drop_loser,supervise_listen,supervise_barge,unsupervise`.
   That opens what is implemented on this database only.
2. Point the test DID at a queue with both agents enrolled, strategy
   `ring_all`, recording on, a maximum wait of 60 seconds and overflow to
   voicemail.
3. Turn on Connect debug logging, so each step logs the webhook parameters and
   the VoiceML returned. File each step's log lines on the estate task as its
   receipt.

Each step below names what it must show. When a step passes, add its
capabilities to `VOICETEL_PROVEN` in one commit per step, citing the receipt in
the commit's task record.

| Step | Do | Must show | Opens |
|---|---|---|---|
| P1 | Place one inbound call; replay one captured request with a changed field | The call is accepted; the replay gets "Invalid VoiceTel request!" and an ERROR line | (signature: already on) |
| P2 | Call the DID with no agent ready | The caller hears "next in line" and a 20-second pause, then the same again: the conference `waitUrl` is posted, accepts `Say`, `Pause` and `Redirect`, and is posted with the caller's own `CallSid` | `park`, `hold_loop` |
| P3 | Make one agent ready while the caller holds | The agent's phone rings showing the caller's number; the answered leg posts to `queue/agent/<id>` only after the answer and joins from what that returns; the room's status callbacks carry `FriendlyName` and `ConferenceSid`; a participant update addressed by that `ConferenceSid` succeeds | `offer_leg`, `bridge_winner` |
| P4 | Both agents ready and answering in the same instant; repeat with the second a few seconds after the first | The first agent talks to the caller; the second leg is removed from the room, or hung up without joining when it answers later, and the caller and the first agent stay bridged | `drop_loser`, `cancel_leg` |
| P5 | Both ready; nobody answers until the offer times out | Both legs end (`Status=canceled` on a ringing leg) and the caller is offered again | `cancel_leg` |
| P6 | Caller hangs up while an agent's phone rings | The task is abandoned and the ringing phone stops. Repeat with the agent answering at the moment the caller hangs up: the agent's leg ends, and no agent stays alone in a new room | — |
| P7 | Let the caller hold past 60 seconds | The caller is moved out of the room, hears the voicemail prompt and the beep, and the message is filed on the call | (`redirect_leg`, `voicemail`: already on) |
| P8 | A supervisor listens to a connected call | The supervisor hears both sides and is not heard | `supervise_listen`, `unsupervise` |
| P9 | A supervisor barges | All three hear each other | `supervise_barge` |
| P10 | The winning agent hangs up first | The room ends, the caller's leg ends, the task finishes | — |
| P11 | A connected call with recording on | One recording is filed on the call | (`record_bridge`: already on) |

## What VoiceTel does not do yet

These stay off whatever the proving parameter says, because nothing implements
them on VoiceTel:

- whisper (coaching): the participant update the SDK exposes carries only
  muted and hold;
- callbacks, so a VoiceTel queue must not use overflow to callback, and the
  callback offer is never made;
- answering-machine detection, chat and SMS queues;
- campaigns: the campaign's call program is still rendered by Twilio.

## Assumptions the proof settles

- The conference `waitUrl` is fetched with POST and the waiting caller's
  `CallSid`, and honours `Say`, `Play`, `Pause` and `Redirect` (P2).
- Participant update and removal take the `ConferenceSid` from the room's
  status callback (P3, P4).
- Ending a call with `Status=completed`, then `canceled`, stops a ringing
  agent leg (P4, P5).
- Call status callbacks spell `canceled` and `completed` or the alternate
  forms the carrier maps (`cancelled`, `complete`) (P5, P6).
- The `Redirect` in an agent call's document is followed when the agent
  answers, not when the call is placed (P3, P6).
- Agent legs join with `endConferenceOnExit=false`, so removing a loser never
  ends the room, and the winner's hangup ends the room through REST (P4, P10).
- `From` on the REST call is shown as the caller's number on the agent's phone
  (P3).
