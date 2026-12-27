# Set up Textable

Open **Connect → Configuration → Providers → Textable → Settings → Set up a number**, or
**Set up Textable** on a number. It takes an active Odoo system administrator
with access to the number's company. One step shows at a time, with the
progress bar on top, Back and Continue at the bottom, and a short progress
log of what each step did.

1. **Number.** Pick the Textable number. Its phone number, Textable user ID
   and the Textable address show under it. **Check connection** is optional:
   one read-only `GET /api/canned-responses` with the number's token, nothing
   sent. A warning says when the number is archived, its 10DLC campaign is not
   approved (the verification text in step 4 would be refused), or the
   Textable address is not set. **Add a number (new tab)** opens Numbers.
2. **Address.** Pick where Textable posts texts. The choices are the
   number's company's website domains (`website.domain`, when Website is
   installed, and only when a system administrator last wrote that website,
   since website designers can edit it), then this database's
   `connect.api_url` and `web.base.url`. Only https addresses are offered,
   as scheme and host, and nothing typed by hand is accepted: a value
   outside the list is refused on write and again before the URL is made. Pick an
   address Textable can reach directly; a host behind a bot filter can drop
   its posts (2026-11-10: the Cloudflare-fronted www host received none,
   an odoo.com host worked).
3. **Install in Textable.** **Create relay URL** mints a new path token for
   the number's Textable user on the picked address
   (`connect.textable.relay._textable_rotate(user, origin=...)`) and shows
   the full URL once, with a copy button, next to four numbered steps: sign
   in to Textable as the user who holds the number (its address and user ID
   are shown, the ID with a copy button), go to Integrations and open Message
   Relay, paste the URL into its webhook URL field, save and press Continue.
   The URL lives only on this transient wizard row, readable only by the
   system administrator who opened the wizard, and is cleared when the wizard leaves the step. Odoo keeps
   only its sha256, and the URL is never logged. When the user already has a
   relay URL, the step says when and on which host it was made; Continue keeps
   it, and **Replace relay URL** (with a confirmation) stops the old URL for
   every number that user holds.

   The install is manual on purpose. Textable's self webhook write
   (`POST /api/users/{id}/webhook`) answers auth_failed for the number
   credential, so the wizard has no automatic path and writes nothing to
   Textable.
4. **Verify.** Enter your mobile number and press **Send verification text**.
   Odoo sends one text (`Odoo relay check <16 hex>. No reply needed.`) from
   the number through the normal send gate; Textable echoes it to the relay
   URL. Press **Refresh**:
   - With no organization id configured, the echo is held, not journaled, and
     names the organization id. **Confirm organization ID** stores it
     (`textable_organization_id`). Only the exact echo of this text, outbound,
     on its own user's URL, within ten minutes, is held.
   - With an organization id configured, the echo reconciles the
     verification message (it takes the echo's MessageID), and Refresh marks
     the step verified.
   A text Textable refuses awaits nothing. An unknown outcome is never sent
   again; its echo is still awaited. Continue appears once the step is
   verified.
5. **Done.** The number, the relay address and the organization id. Finish
   closes the wizard.

Changing the number or company sends the wizard back to step 1; changing the
address after step 2 sends it back to step 2. A change to the number's
binding (company, account, phone, active, credential keys, campaign, caps,
assignments) or to the tenant detected on the next action clears all
progress. Wizard state cannot be set through RPC writes, creation defaults or
context: only the number, company, address and mobile number are inputs.

The number form's **Rotate relay URL** still exists and issues the URL on the
database's public URL, as a one-time notification.

## Tests

`tests/test_onboarding.py` covers the address choices (website domains per
company, designer-written domains left out, a number in another company, database addresses, https only, typed values refused on create,
write and rotation), the relay URL (made on the picked address, hash stored,
public origin recorded, absent from logs, unreadable by another administrator, progress and evidence, cleared on
leaving the step, replacement stops the old token), verification with and
without a configured organization id, the exact-echo rules, refused and
unknown sends, step gating, Back, binding invalidation and real-actor checks.
`tests/test_onboarding_tour.py` walks the browser through steps 1 to 4 and
back without any Textable request. All provider traffic is mocked.
