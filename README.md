# Connect

Connect puts calling, texting and voice workflows inside Odoo 19. Harrison Consulting, LLC maintains it here as one public repository. It began as a fork of Oduist's public Connect modules, and every Connect module we maintain now lives in this repository.

Upstream public source:
- https://github.com/oduist/connect_addons
- https://github.com/oduist/connect_addons_ng

## How it is built

`docs/ARCHITECTURE.md` explains the core, the provider seams, how to add a carrier or a device and how admins manage Connect in Odoo. `docs/STANDARD.md` holds the rules every module follows.

## Licence

Every module directory holds its own `LICENSE`, and that file governs the module. All but two modules are under the Business Source License 1.1, with the same parameters Oduist uses for Connect 19.0:

- **Production use:** you may make production use of the module for any purpose, including commercial purposes.
- **Change Date:** the fourth anniversary of the first publicly available distribution of a version under the licence.
- **Change License:** on that date the version becomes available under the GNU Lesser General Public License, version 3.0 or later (LGPL-3.0-or-later).

Every module manifest declares `'license': 'Other proprietary'`, as Oduist's own Connect manifests do, because Odoo has no closer licence key for the Business Source License.

None of these modules checks a licence key, asks for activation or contacts a licensing service.

A module whose work started elsewhere also carries a `NOTICE` naming the original author, the release it was copied from and what was changed here. Keep the `LICENSE` and `NOTICE` with every copy, modified or not. The repository-level `NOTICE` lists every module with its licensor and the third-party code it bundles.

## Which modules are where

**Written by Harrison Consulting.** Licensor: Harrison Consulting, LLC.

`connect_apidaze`, `connect_caller_intel`, `connect_endpoint`, `connect_grandstream`, `connect_learning`, `connect_mass_mailing_sms`, `connect_notifications`, `connect_portal`, `connect_s3`, `connect_sms`, `connect_stripe`, `connect_stripe_enterprise`, `connect_textable`.

**Derived from Oduist's public Connect releases.** Each carries Oduist's BSL 1.1 text, with Oduist OÜ as Licensor, and a `NOTICE` naming the release it came from. Our changes are under the same terms.

`connect`, `connect_crm`, `connect_elevenlabs`, `connect_elevenlabs_helpdesk`, `connect_elevenlabs_knowledge`, `connect_elevenlabs_sale`, `connect_freeswitch`, `connect_freeswitch_website`, `connect_helpdesk`, `connect_pbx` (split out of `connect`), `connect_twilio`.

These modules were copied from Oduist releases that predate Oduist's BSL 1.1 release of Connect 19.0 (oduist/connect_addons_ng 6af5922e, 2026-12-21), which were distributed under Oduist's earlier terms. A sync of their code onto that release follows, so that the code itself derives from it.

**Written by Oduist, never released publicly by Oduist.** `connect_ai`, `connect_callout`, `connect_enqueue`, `connect_enterprise`. Oduist distributed these four privately. On 2026-12-22 Oduist gave us permission to port them into this repository. Each `NOTICE` names Oduist OÜ as the original author, and Harrison Consulting, LLC is the Licensor of our modifications, which make up most of each module today.

**Contributed by VoiceTel Communications.** `connect_voicetel` began as VoiceTel's contribution to Oduist's public Connect repository, and we adapted and extended it. Its `NOTICE` credits VoiceTel Communications as the original author, and Harrison Consulting, LLC is the Licensor of our modifications.

**Under Oduist's 2025 terms.** `connect_byoc` and `connect_website` have no BSL 1.1 release from Oduist. They stay under the terms in their own `LICENSE` files, which limit production use and change to an open licence on 1 October 2028. Read those files before you use either module.

### What some modules need from outside this repository

- `connect_caller_intel`, `connect_elevenlabs`, `connect_enqueue`, `connect_enterprise` and `connect_learning` need OCA `queue_job`, and so does every module that depends on them, such as `connect_portal`.
- `connect_helpdesk`, `connect_elevenlabs_helpdesk` and `connect_stripe_enterprise` need Odoo Enterprise.
- `connect_voicetel` needs the `voiceml` Python package from VoiceTel. See `requirements.txt`.

## Fork it, run it, send changes back

1. Fork this repository on GitHub, and work on the `19.0` branch.
2. Add the repository's folder to your Odoo addons path. Install the Python packages in `requirements.txt`, and `queue_job` where a module above needs it.
3. Keep each module's `LICENSE` and `NOTICE` in your fork. Add your own copyright line to a `NOTICE` when you change a module.
4. To send a change back, open a pull request against `19.0`. Keep it to one change, give each manifest you touch a version bump, and add a migration when stored data changes.

We pull upstream Connect improvements in with `scripts/sync-ng-upstream.sh`, which merges Oduist's Connect NG releases while keeping our changes on top.

This repository is maintained independently by Harrison Consulting, LLC. It is not endorsed by, sponsored by or affiliated with Oduist OÜ or VoiceTel Communications. Some module display names keep the upstream wording, for example "Oduist Connect Twilio", only to name the original work a module derives from.
