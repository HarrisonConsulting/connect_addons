# connect_voicetel

VoiceTel VoiceML provider for Connect: calls, numbers, SIP domains and
credentials, call flows, voicemail, recordings, SMS and a JsSIP browser
phone, on VoiceTel's `voiceml` SDK. Administrator and user guides are in
[`docs/`](docs/index.md); the design is in [`docs/spec.md`](docs/spec.md)
and [`docs/adr-066-connect-voicetel-provider.md`](docs/adr-066-connect-voicetel-provider.md).

## Origin

Written by Michael Mavroudis (VoiceTel) as oduist/connect_addons_ng PR #230
(head a3f94860), grafted verbatim and then adapted to this repository's
core and hardened in separate commits. Version 19.0.4.0.0 continues the
`connect_voicetel` version line of this repository (19.0.2.x module,
19.0.3.x retirement shim); see `migrations/19.0.4.0.0` and `hooks.py`.
It replaces `connect_voiceml`, which is no longer shipped.

## Licence record

- **Module**: Business Source License 1.1 (see `LICENSE` and `NOTICE`).
  VoiceTel Communications wrote the original work; Harrison Consulting,
  LLC is the Licensor of its modifications. The manifest declares
  `Other proprietary` and the author VoiceTel Communications, Harrison
  Consulting, LLC. Routing, rendering, originate and messaging run with
  no licence check.
- **voiceml SDK** (PyPI `voiceml`, pinned `>=0.9.5,<0.10`): MIT with the
  Commons Clause restriction (`LicenseRef-MIT-Commons-Clause`), copyright
  VoiceTel. The Commons Clause forbids selling the SDK itself or a product
  whose value derives substantially from it; check this before offering
  the module commercially.
