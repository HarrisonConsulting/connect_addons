# Connect architecture

Connect is one core module, `connect`, and a ring of modules that plug into it. This page says how the pieces fit, how to add a carrier or a device, and the order in which the code reaches the target shape. `docs/STANDARD.md` holds the rules every module follows.

## Layers

| Layer | Modules | Depends on |
|---|---|---|
| Core | `connect`: softphone, calls, recordings, messages, channels, users, numbers, contact policy | Odoo only |
| Carriers | `connect_twilio`, `connect_voicetel`, `connect_apidaze`, `connect_freeswitch`, `connect_byoc`, `connect_textable` | core (`connect_byoc` also on `connect_twilio`) |
| Devices | `connect_endpoint`, `connect_grandstream`, `connect_pbx` | core |
| Features | `connect_enqueue`, `connect_callout`, `connect_ai`, `connect_sms`, `connect_s3`, `connect_caller_intel`, `connect_portal`, `connect_stripe`, `connect_enterprise` | core |
| Integrations | `connect_crm`, `connect_helpdesk`, `connect_website`, `connect_elevenlabs` and its glue modules | core and the Odoo app they join |

A feature or integration never names a carrier. When it needs something a carrier does, it asks the carrier seam, and the seam answers for whichever carrier the account belongs to. Today 10 of the 29 modules still depend on `connect_twilio` directly; the order below removes all but `connect_byoc`.

## Providers

A provider is one configured account with one outside service: a Twilio account, a VoiceTel account, an S3 bucket, an ElevenLabs workspace. It is a record, so a company can hold two Twilio accounts side by side.

The provider record carries:

- `code`, a selection each provider module extends with `selection_add` and an `ondelete` policy;
- `kind`: carrier, storage or speech;
- `state`: disabled, test or enabled;
- `company_id`, and `module_id` with `module_state`, so an admin can install a provider from its card;
- `is_default_voice`, `is_default_message` and `is_default_webrtc`, each unique per company;
- the capabilities it offers, and any an admin has switched off;
- its health (`health_state`, `health_checked_at`, `health_message`) and its webhook URLs, read-only, for the admin to paste into the vendor's console;
- its credentials, as `connect_secret` fields.

Users are assigned to providers through `connect.user.provider`, which carries the user's role on that account.

Today this record is `connect.tool` with an `adapter` field, and the company-wide choice of carrier sits in `rest_provider`, `webrtc_provider`, `originate_provider`, `message_provider` and `recording_storage` on the settings. The rename to `connect.provider` and the move of those choices onto the record are steps 2 and 5 of the order below.

## Seams

A seam is an abstract model in core that names a set of capabilities. A provider module implements a capability by defining one method named `_<seam>_<capability>_<code>`. The seam finds the method, calls it, and refuses with a `UserError` when the provider does not offer that capability.

| Seam | Prefix | Capabilities |
|---|---|---|
| `connect.carrier` | `_carrier_` | queue and campaign control; the voice controls (answer, hold, transfer, mute and the rest); originate, hangup; message send and parse; route rendering; number sync and configuration; WebRTC token; account provisioning; webhook verification; connection check |
| `connect.storage` | `_storage_` | store, fetch, delete, owns_copy, delete_ready |
| `connect.speech` | `_speech_` | transcribe, tts, agent |
| `connect.endpoint.vendor` | `_vendor_` | provision_config, account_ceiling, line_ceiling, registration_event |

Three rules keep the seams honest:

1. **Capabilities are inferred from the methods that exist.** `connect/tools/carrier_contract.py` is the one list of the steps core asks a carrier for, with each step's signature and the core method that asks. Each carrier answers the steps it does not take, with a reason, in `carrier_answers.py` at the root of its module. A provider offers a capability when its module defines the method, an admin has not switched it off, and the module's narrow hook does not withhold it.
2. **Capabilities are data.** `connect.capability` records carry `key`, `seam`, `required` and `help`, so an admin sees what each provider can do and can switch a capability off. A harness test asserts that the data keys equal each seam's capability constant.
3. **Every implementation passes the contract test.** It fails on a step that is neither implemented nor answered, on an answer beside an implementation, on a different signature, on a step core does not ask for, and on a step nothing in core leads to. `python3 scripts/carrier_matrix.py` applies the same rules without Odoo and draws what every carrier does. Each provider module subclasses its seam's contract test, which runs every offered capability against a fake transport with the network blocked.

Today the queue and campaign capabilities are moving onto `connect.carrier` in this form, and the voice controls still dispatch from four methods on `connect.channel` and an originate patch installed in `_register_hook`. Step 3 moves them onto the seam.

## Messages

A carrier only parses its own payload into an inbound message. Core's `connect.message` receives it: one receive path, one place for contact policy, media and threading.

## Webhooks

A carrier's public routes keep their paths. Each carrier module defines `_auth_method_connect_<code>` on `ir.http`, and its routes declare `auth='connect_<code>'`. Odoo calls an auth method with no arguments, so the method is per carrier: it resolves the provider account from the payload's account id, or the one enabled account of that code; it calls the carrier's `verify_webhook` capability on the raw URL and form; it fails closed; and it binds the webhook user with the provider in context.

Today five controllers carry their own `check_signature`. Step 4 replaces them.

## Credentials

A secret field is declared with `connect_secret=True`, a field parameter registered through `_valid_field_parameter` the way Odoo's payment providers register theirs. The field is not stored; its inverse writes the system parameter `connect.provider.<id>.<field>`, which is the key the Vault resolver binds to. Only `base.group_system` reads it. Deleting the provider deletes its keys.

## Devices

`connect.endpoint.profile` is data: vendor, model, account and line ceilings, a QWeb provisioning template and a firmware reference. A `connect.endpoint` is one physical device with a profile, MAC, serial, IP, a provisioning token and chatter. Each account it registers is a `connect.endpoint.account`. The phone fetches its configuration from `/connect/provision/<token>/<mac>.<ext>`.

Adding a device model is adding a profile and a template. Adding a device vendor is a module that implements the `connect.endpoint.vendor` seam.

## Browser phone

There is one softphone. It asks `provider.webrtc_transport` which transport to load, and each carrier ships its own transport and SDK under `static/src/transports/`. Core ships no carrier SDK.

## Routing

Numbers, extensions, call flows, call-flow choices, caller ids and per-user call flows share abstract mixins in `connect/models/routing/`, with one list of text-to-speech languages. Whether the concrete tables also merge into core tables keyed by `provider_id` is an open decision; it is the last step if it is taken.

## The worked example

`connect_demo` is a provider and a device that never touch the network. It is the example to copy, the fixture for tours, and the provider core's own tests run against. The test harness ships `FakeTransport`, `NoNetwork`, `ProviderContract`, `DeviceContract` and `make_connect_user`.

## How to add a carrier

1. Create `connect_<code>` from `connect_demo`'s layout, depending on `connect` only.
2. Extend `connect.provider.code` with `selection_add=[('<code>', '<Vendor>')]` and `ondelete={'<code>': 'set default'}`.
3. Declare the account's credentials as `connect_secret=True` fields and its other settings as ordinary fields with `help=`.
4. Implement each capability as `_carrier_<capability>_<code>`. Answer every step you leave out in `carrier_answers.py`, with a state and a reason; the seam refuses it in plain words.
5. Define `_auth_method_connect_<code>` and give the webhook routes `auth='connect_<code>'`.
6. Put the browser transport, if any, in `static/src/transports/`.
7. Add the module's install card, its README in the standard shape, and one `ProviderContract` subclass.

## How an admin manages Connect in Odoo

- **Settings → Connect** turns modules on and off, grouped as Providers, Devices, Features and Integrations, and links to Providers.
- **Connect → Providers** is a kanban of every account and every installable provider. A card installs its module; a record opens a form built from what the module declares: credentials, webhook URLs to copy, capabilities with switches, defaults, and one Check connection button. One setup wizard walks a new account through the steps its module lists.
- **Connect → Devices** lists phones by profile, with their accounts, last registration and provisioning link.

## Order of work

Each step lands on `19.0` through the repository gate with its contract test, and is done when every installed database upgrades at 100/100 health.

1. **Security and schema hygiene.** Group-restrict the remaining credential fields, compare tokens in constant time, index webhook lookup keys, remove request-cursor commits, delete dead assets and tests. Done when the indexes exist and the gate is clean.
2. **Registry and seam base.** Rename `connect.tool` to `connect.provider` and `adapter` to `code` in one allowlisted migration; add `connect.seam`, `connect.capability`, the Providers screens, `connect_demo` and the harness. Done when no `adapter` value is left unmapped and the kanban works on a real page.
3. **Dispatch.** Softphone, originate and messaging move onto `connect.carrier`; the `_register_hook` patch goes. One carrier at a time.
4. **Credentials and webhooks.** `connect_secret` fields and per-carrier auth methods; a migration copies each credential, reads it back, then blanks the old column. Done when recorded webhooks replay clean through the fake transport and on a production copy.
5. **Defaults.** The settings selectors become `is_default_*` and assignment roles, mapped in `end-migrate.py`.
6. **Storage and speech.** S3, ElevenLabs and the transcription service become provider codes, with one storage screen.
7. **Routing mixins** and one text-to-speech list; `connect_pbx` stops using Twilio models.
8. **Transports.** The Twilio SDK leaves core; FreeSWITCH and the portal use the registry. A real-page tour per transport.
9. **Devices.** Profiles, the provisioning route, Grandstream as data and a template, FreeSWITCH and APIdaze endpoints as accounts.
10. **Feature decoupling.** Carrier-specific feature code moves to `auto_install` glue modules, and the layering check fails CI.
11. **Unified routing tables**, if that decision is taken.

Steps 7 and 8 can run beside 6 and 9. This page changes as each step lands; a finished step leaves the list and its result moves into the sections above.
