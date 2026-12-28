# Numbers & Call Routing

## Phone numbers

Use [Number orders](admin/number-orders.md) to search, buy, link or release
an individual number. Check registration requirements and the selected
address before purchase. For a US port wait for completion and confirmed
ownership before linking. Review incoming handlers separately after linking.

Manage inbound DIDs under **Connect ▸ Configuration ▸ Telephony ▸ Numbers ▸ Twilio**
(`connect.twilio.number`).

| Field | Description |
|-------|-------------|
| **Phone Number** | The DID in E.164. |
| **Friendly Name** | Label from Twilio. |
| **SID** | Twilio Phone Number SID (populated by sync). |
| **Destination** | Where inbound calls to this number go: **User**, **Call Flow**, **Queue** or **TwiML**. |
| **User / Call Flow / Queue / TwiML** | The target record for the chosen destination. |
| **Ignore** | Skip this number during sync. |
| **Voice / Message URLs** | Proposed webhook URLs. |

![New Twilio number form](images/number-form.png)

*A Twilio number — set **Destination** to User, Call Flow, Queue or TwiML to route
inbound calls.*

Use **Configuration → Providers → Twilio → Settings → Import** to preview numbers and DID caller IDs,
then apply the local changes. Saving a destination updates the Odoo dial
plan. If the number already points to `/twilio/webhook/number`, the next
inbound call uses the new destination. Otherwise [compare and publish the
route](configuration.md#publish-a-route). Publish SMS and region changes
individually.

## Extensions

Manage internal extension routing under **Connect ▸ Configuration ▸ Telephony ▸ Extensions ▸ Twilio**
(`connect.twilio.exten`).

- **Number** — the extension digits, unique within Twilio. There is no enforced
  length limit, but keep extensions to 4 digits or fewer: click-to-call treats
  anything longer as an external number, and the caller-ID mapping heuristics
  only recognize extensions up to 4 digits.
- **Destination** — a polymorphic reference to a **User**, a **Call Flow**
  (`connect.twilio.callflow`), a **Queue** or a **TwiML app** (`connect.twilio.twiml`).
- A **TwiML preview** shows what the extension renders.

Extension uniqueness is **per provider** — a Twilio extension `100` is
completely independent of a FreeSWITCH extension `100`. Nothing gets an
extension automatically: users, call flows and TwiML apps each have a manual
button on their form (**Twilio Extension** on the user, **Extension** on call
flows and TwiML apps) that creates or edits the extension.

!!! note "An extension is never taken over silently"
    Saving is refused, with the reason on screen, if the number is already in
    use — even by an extension that currently points at nothing — or if the
    destination you picked is already reached on another extension.

    So moving a user to a different extension is two deliberate steps: clear
    the destination on their current extension (or renumber it), then assign
    the new one. Freeing an extension always releases the user — clearing its
    destination, pointing it at someone else, or deleting it.

    **Duplicate** gives you the next free number with no destination set, for
    the same reason.

## Outgoing caller IDs

Manage the numbers your users present on outbound external calls under
**Connect ▸ Configuration ▸ Telephony ▸ Caller IDs ▸ Twilio** (`connect.twilio.outgoing_callerid`).

| Field | Description |
|-------|-------------|
| **Friendly Name** | Label. |
| **Number** | E.164, unique, **must start with `+`**. |
| **Type** (`callerid_type`) | **Verified number** — an external number verified through Twilio validation; **Own number** — a Twilio-owned incoming number mirrored here by sync (no validation needed). |
| **Default** | One caller ID may be the default. It must belong to the active account and is used for users without a personal caller ID. A verified-number record must be **validated** first. |
| **SID** | Twilio OutgoingCallerID SID. |
| **Users** | Users assigned this caller ID. |

![New outgoing caller ID form](images/callerid-form.png)

*Adding an outgoing caller ID. Only one caller ID can be the default.*

### Validating a caller ID

Twilio requires ownership verification for numbers you do not own on Twilio.
Validation is available in the **US1 region only** — the **Validate** button
raises an error in other regions:

1. Press **Validate** on the caller ID — Twilio returns a **validation code**.
2. Twilio calls the number; the callee enters the code.
3. Twilio posts the result to `/twilio/webhook/outgoing_callerid`, which updates
   the record status.

Removing a local row leaves Twilio unchanged. **Remove in Twilio** works
only for an unused external caller ID with routing changes enabled. The
number will need verification before reuse. Managed name changes check the
remote account, number and SID first. To import a number that is already
verified, select **Verified caller IDs** on **Import**. This workflow never
releases a purchased phone number.

## Outbound call routing (summary)

When a user places a click-to-call (and their `originate_provider` is `twilio`):

1. The number is normalized; anything longer than 4 digits is treated as
   external and prefixed with `+`.
2. The user's first call-flow leg (`client` or `sip`) determines whether the
   call is delivered to the browser (`client:`) or to a SIP endpoint.
3. If the dialed number matches an internal extension, that extension's TwiML is
   used; otherwise an external `<Dial>` TwiML is built with the user's (or the
   default) outgoing caller ID.
4. A recording status callback is attached when the user has call recording
   enabled, and a `connect.channel` row is created to track the leg.

WhatsApp voice calls follow the same path but dial through the user's WhatsApp
sender number instead of a PSTN caller ID.
