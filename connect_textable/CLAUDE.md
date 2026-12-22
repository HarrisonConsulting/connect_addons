# connect_textable

SMS carrier for Connect through a provider's white-label Textable tenant
(spec 5.29.16@85ffb089, sha256 in `tools/textable_client.py`). Depends on
`connect` only. It sends with `POST /api/send` and receives inbound
messages and outbound echoes on the unsigned per-user Relay webhook.
The provider's name and website are `textable_provider_name` and
`textable_provider_url` on `connect.settings`, empty by default; Set up a
number shows them only when a name is entered.

## Decisions it implements

- **D1 wire hygiene.** The body is exactly `{to, from, message}`;
  `sendStatus`, `type`, `sendAt`, `reminder` and `media` are refused
  (`build_send_body`). `requests` only, a fresh Session with
  `trust_env=False`, timeout (3, 10), no redirects, and the response body is
  never read.
- **D1 / F2 honest states.** accepted shows as "sent, delivery
  unconfirmed". ambiguous (read timeout, 5xx, any unclassified error) shows
  as "unknown" (status `unknown`, never `failed`), so neither Retry nor any
  cron resubmits it. Other outcomes show as failed with their code. On a
  Textable message the form's Retry is `action_textable_retry`, which sends
  through the message's own number and the same gate; core's Retry is
  hidden there, because the other carriers' `action_retry` resends through
  the current user's provider.
- **D3.** The carrier module is `connect_textable`; the `sms.sms` bridge is
  `connect_sms` (out of scope here).
- **D5 secrets.** Applications use ordinary `ir.config_parameter` reads.
  Scoped deterministic parameter keys bind each company, number and Textable
  account; shared Vault interception owns custody when installed. Community
  operation needs no Vault addon. Missing or unresolved URI values refuse.
  No consumer migration copies legacy credentials.
  Textable
  posts to each user's own relayWebhook (F11), so each Textable user has its
  own relay URL (`connect.textable.relay`, made by a system administrator in
  the "Set up Textable" wizard on a picked https address, or from a
  number's "Rotate relay URL"). Its path token is stored only as sha256 and
  compared with `hmac.compare_digest` against every configured hash; the
  payload's TextableUserID must be the user the token was issued to, and
  TextableOrganizationID must match. Payloads not to or from a number that
  user holds are dropped without a write. AccessToken is never logged or
  stored. A werkzeug log filter redacts the relay path. Relay strings with
  control characters, and phone fields that are not digits, are refused
  as malformed before any query. While no organization id is configured,
  the "Set up Textable" wizard (step 4, Verify) can learn it: it sends
  one verification text and arms that user's relay for ten minutes with the
  sha256 of the text (16 random hex digits) and its two numbers. Only that echo, outbound and on
  its own user's URL, is held (`'held'`, nothing journaled); its
  organization id waits for the administrator to confirm it, and every
  other post is still refused. Posts refused before a token matches log
  one CRITICAL line per minute, which counts the rest; rate-limit the path
  at the proxy too (`limit_req` on `/textable/webhook/relay/`).
  `data/neutralize.sql` archives numbers and blanks relay hashes, preserving legacy migration data.
- **D6.** Odoo is the only scheduler: no `sendAt`, no `reminder`.
- **D7, local copy.** `connect.message._textable_check_send_allowed` is
  the locked gate: assigned sender (or system context), approved campaign, NANP
  destination, phone.blacklist, per-number hourly and daily caps, and a
  per-recipient daily cap. **These checks move to connect core**;
  the real actor/company/assignment check also runs before credential reads; sudo alone grants no credential authority. Inbound STOP /
  START change phone.blacklist only for an owned ToNumber, within the
  number's hourly cap. Opt-out wording is matched as a whole message with
  punctuation, emoji and separators ignored (STOP, STOP ALL, END, CANCEL,
  QUIT, UNSUBSCRIBE, OPT OUT, REVOKE). A START lifts only the STOPs sent to
  the same number, and removes the global entry only when a STOP through
  this module made it and no STOP through another number still stands
  (`connect.textable.optout`).
- **Policy fields.** The 10DLC campaign fields and the four caps of a
  number can be changed only by a system administrator; a Connect admin
  manages everything else on a number.
- **F3.** Each send uses the token of the sender number's own Textable user.
- **F13.** `send()` acts only when `_get_message_provider()` returns
  `textable` (crons route with the `connect_tool_id` context key) and
  otherwise calls `super()`.

## Send path

`send()` → `_textable_send()`: resolve and authorize the sender, build the client (a
configuration error leaves nothing behind), then claim a
`connect.textable.send` intent through `registry.cursor()`: read committed,
an advisory lock per number, the gate, and a unique `send_key`. The intent
commits before the POST. An intent in flight, accepted or ambiguous under
the same key is never posted again; a definite failure may be, as a new
claim (`claimed_at`, which the caps count from). A caller's
`idempotency_key` is bound to its sender, recipient and body: reusing it
for another message is refused (`idempotency_conflict`). The claiming
transaction holds an advisory lock on its intent until it ends; a
duplicate that finds that lock held, or the message committed after its
own snapshot, is refused instead of recording a second row. The outcome
is written through a second cursor, and the `connect.message` is created
in the caller's transaction, linked by `textable_send_key` (the caller's
snapshot cannot see the intent row, so there is no foreign key).

Echoes (`MessageDirection: out`) reconcile a unique unconfirmed or unknown
send with the same sender, recipient and body hash within 15 minutes;
otherwise they are journaled as foreign (a send made in the Textable app).
An echo that lands while the POST is still in flight (the usual case for
a read timeout) stamps the intent; the outcome cursor (read committed)
reads that stamp back, and the message is created as sent with the echo's
MessageID. An echo that lands after the outcome commits but before the
caller's transaction does reaches only the intent at first; the caller
and the relay each queue a post-commit check (`postcommit`, one cursor
per transaction) that copies the intent's echo onto its message, and
whichever commits last finds both rows. A caller that rolls back leaves
the echo on the intent, where a later send under the same key reads it.

## Nothing calls out by itself

No install hook, no cron. The only outbound requests are a send, the
admin-only "Test connection" (one `GET /api/canned-responses`), the
admin-only "Send test message" wizard, the onboarding wizard's
verification text and Retry on a failed message, all through the same
gate. The wizard calls `_textable_send` with its number
record, not `connect.message.send()`, so it does not exercise provider
routing (F13): no UI calls `send()` for Textable. Routing is proven by
`test_textable_coexistence`, or live by a `send()` made as an assigned
Connect user whose provider is `textable`.

## Bench

Use a clone of a database, never production. Name the module and update
every tagged one: `odoo-bin -c <conf> -d <db> -u connect,connect_textable
--test-tags /connect_textable,/connect --stop-after-init`. Tests patch
`requests.Session.send`, the method Odoo's `BlockedRequest` guard patches,
so the client's own request preparation (headers, timeout, redirects off)
runs for real; any unmocked call ends as an ambiguous outcome, never a
live one. A supervised live send (T7a) needs a dedicated Textable user that
holds only a sandbox DID, an approved campaign on that number, and the
relay URL from "Set up Textable" pasted into that user's Message Relay.
