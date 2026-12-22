# Account Configuration

## Getting a VoiceML account

A VoiceML account is provisioned by VoiceTel on top of a verified VoiceTel
customer account. Complete these steps before configuring the module:

1. **Sign up** at <https://voicetel.com/signup/> and create your VoiceTel
   customer account.
2. **Complete KYC** (know-your-customer verification) in the VoiceTel
   customer portal. VoiceTel reviews the business details and identity
   documents you submit; phone numbers and outbound calling are only
   enabled once the verification is approved.
3. **Request a VoiceML account** by email to
   [support@voicetel.com](mailto:support@voicetel.com) from the address you
   signed up with. State that the account is for the Odoo Connect VoiceTel
   module. VoiceTel answers with the VoiceML **Account SID** (`AC…`) and the
   **API key**.

!!! warning "The API key is shown once"
    VoiceTel issues the API key a single time. Store it in the module
    settings immediately; a lost key has to be rotated by VoiceTel support.

A system administrator saves the Account SID and API key on the standard
**Settings** screen, under **Connect ▸ VoiceTel**. Everything else stays on
**Connect ▸ VoiceTel ▸ Configuration ▸ Settings**, which edits the VoiceTel
fields of the shared Connect settings record. **Set up VoiceTel** and **Add a
person**, in the same Settings block, walk through the rest one step at a time.

### Where the key lives

The Account SID is the system parameter `connect_voicetel.account_sid` and the
API key is `connect_voicetel.api_key`, read through `get_param`, so Vault can
hold the key. The key box is write-only: leaving it empty keeps what is saved,
and **Remove** deletes the parameter.

Nothing rewrites the old `voicetel_account_sid` and `voicetel_api_key` columns or
their `connect.voicetel_*` mirrors, so an upgraded database keeps working until
someone saves a value here. A parameter always wins over those, and the status
under each box says which one is in use. Removing the parameter puts an older
value back in use, and the status says that too. Version 19.0.2.0.0 once moved
these same parameters into columns and deleted them, and this reverses that, so a
database that never ran that migration may hold an old parameter that wins:
check the status after upgrading. A key that Vault holds with no row on this
database shows **Not saved** while it still works.

## VoiceML account

| Field | Description |
|-------|-------------|
| **Account SID** | The `AC…` identifier of the VoiceML account. |
| **API Key** | The per-account API key issued by VoiceTel. It is the HTTP Basic password for the REST API **and** the key VoiceML signs its webhooks with. Saved write-only on the Settings screen; shown once at issue time on the VoiceTel side. |
| **API Host** | Hostname of the VoiceML REST API, `voiceml.voicetel.com` by default. Change it only for a dedicated or self-hosted VoiceML deployment. |

Press **SYNC VOICETEL ACCOUNT** after saving. The sync:

1. mirrors every VoiceML app as an Application on the account;
2. creates the SIP domains defined in Odoo on the account (credential list
   and registration/call mappings included) and updates existing ones;
3. imports the account's phone numbers and points their voice and SMS
   webhooks at Odoo;
4. imports owned numbers and verified caller IDs as outgoing caller IDs.

Records that exist only on the VoiceML account (domains, applications) are
never imported; numbers removed from the account are removed in Odoo.

!!! warning "Set the API URL first"
    The sync writes webhook URLs built from the Connect **API URL**. A sync
    run with a wrong URL has to be repeated after the URL is corrected.

## Balance

**GET VOICETEL BALANCE** reads the account balance through the
Twilio-compatible Balance resource and stores it in **Current Balance**.

## SIP & browser phone

| Field | Description |
|-------|-------------|
| **SIP Domain Suffix** | Tenant SIP domains are created as `<label>.<suffix>`; `vml.voice.tel` by default. The VoiceML registrar authenticates registrations and calls under this suffix only. The SIP over WebSocket address is tied to the domain: `wss://<label>.<suffix>:8443`. |
| **STUN Server** | Optional STUN server handed to the browser phone. |
| **Browser Phone** | Global switch for the browser phone. Each user additionally has their own switch. |

## Calls

**Fetch Call Prices** marks finished calls for the price cron, which reads
the `price` VoiceML computes from the tenant's rates once a call finalizes.

## Development

**Verify VoiceTel Requests** (default on) validates the `X-Twilio-Signature`
header on every webhook with the API key. Turning it off does **not** let
unsigned requests through: every webhook is then rejected (fail closed), as
it is while no API key is set. The **Auto Sync** toggle (debug mode) stops
Odoo from pushing changes to VoiceML on save; the 19.0.4.0.0 upgrade turns
it off, so the first sync is a deliberate **VoiceTel Sync**.

**API Host**, **SIP Domain Suffix** and **STUN Server** are visible to
system administrators only. The API host must be under `voicetel.com` and
the suffix under `voice.tel`, because the API key is sent to the host; set
the system parameter `connect.voicetel_allow_custom_host` to use another
(a lab install). **Media Hosts** lists extra hosts recordings may be
fetched from; they never receive the API key.
