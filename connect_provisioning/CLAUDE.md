# connect_provisioning

Get phone numbers and register for texting, from Connect, behind a compliance
engine. Depends on `connect` and `mail` only. It makes no carrier request: carrier
work is served by adapter models in the carrier modules, found by registry name.

## Boundary

- Adapters are AbstractModels named `connect.<carrier>.provisioning`, found with
  `name in self.env` in `connect.provisioning.request._adapter(carrier)`. A missing
  adapter raises "Install the <Carrier> module first." Nothing here imports a carrier module.
- Every adapter method takes JSON-able arguments and returns the result dict R
  (`ok, state, carrier_ref, carrier_status, price, currency, price_stated_by, detail, data,
  error_code, retryable, final`). `_normalise_result` fills missing keys.
- Website pages, the opt-in form and the consent ledger live in other modules. This module
  owns the disclosure text, the campaign URL fields and the rules that fetch those pages.

## Models

- `connect.provisioning.request`: one carrier step with a frozen payload, a manager's approval,
  a request key, one call and its recorded result. A plan is a root request whose `step_ids`
  follow it in `sequence`; a step runs only after every earlier step of the plan is done.
- `connect.provisioning.brand`: the registry brand of one company, prefilled from `res.company`.
  `_rec_name` is `brand_name`, so `display_name` is the registry display name.
- `connect.provisioning.campaign`: a texting (10DLC) campaign. It is the single source of the
  HELP, STOP and opt-in texts. Distinct from `connect.campaign` (voice).
- `connect.provisioning.campaign.template`: module data, one per use case.
- `connect.provisioning.disclosure`: versioned public texts. A published row is frozen and
  carries the SHA-256 of its plain text.
  Every company gets a draft of each default text (`disclosure_defaults.py`) at install and at
  company creation; nothing is published for it. A company may instead name its own https page, which
  campaigns then cite and the page rules check.
- `connect.provisioning.finding`: the stored verdict of one rule on one record.
- Transient wizards: number, registration, manual result, finding accept.

## Request life

draft -> review (`action_review` freezes the payload, quotes, runs the engine) -> queued
(`action_confirm`, managers only: no open finding, cap passes, key and fingerprint set) ->
in_flight (cron claims with `FOR UPDATE SKIP LOCKED`, re-runs the engine and the cap under
`pg_advisory_xact_lock`, commits, then makes the one call) -> waiting (not final) or done or
failed. Waiting requests are polled with a 2**n hour backoff capped at a day; VoiceTel campaign
refs go through `status_many`. An `in_flight` row older than 30 minutes becomes `outcome_unknown`.

- Key: `sha256([database uuid, company, carrier, action, resolved payload, attempt])`, unique.
  Fingerprint: the same without the attempt, unique while the request is not cancelled or failed.
- Retry (manager): a failure the carrier states changed nothing takes the next attempt;
  `outcome_unknown` on an action the adapter lists in `idempotent_actions` keeps its key while
  `submitted_at` is inside `timing.REPLAY_WINDOW`; anything else needs a new request. A waiting
  request with no `carrier_ref` fails as `outcome_unknown` at its first poll.
- The dispatch runs inside a savepoint, so an adapter that raises leaves the committed `in_flight`
  row and the request ends `outcome_unknown`.
- Local steps (`assign`, `packet`, and attach or detach on a carrier with no attach step) run through
  the same claim. A `packet` waits for the operator's result (`connect.provisioning.manual.result.wizard`).
- Spend cap: `res.company.connect_provisioning_monthly_cap`; priced actions are order, brand_submit
  and campaign_submit, and any request's reported `price_charged` counts. `_cap_failure` is the one
  source for the check at confirm, at submit and for rule NR-05.
- Later steps of a plan that name no number take the number of the order or packet step when it is done
  (`_share_e164`); the campaign lists a number from its done attach steps.
- An order on a carrier whose capabilities say `sync` first runs `adapter.sync(company_id)`; a failed sync
  sent nothing, so the request fails retryable. An order answered `ok` and not final on a carrier with no
  `status` is done: the assign step lands it with `land(company_id, e164, before=<order result.before>)`,
  then `assign(..., agent, extension, agent_id=<the chosen mnx.agent id>)`, and gives the landed number to
  the order and the later steps. A land that is not final fails retryable.

## Compliance

`compliance/rules.py` holds `RULES`, each a `Rule(code, applies_to, severity, source, check)`; a check
reads plain attributes and returns failure messages. Facts that need a search are methods on the record.
`compliance/engine.py` upserts one finding per (rule, record), resolves findings that pass and keeps a
warning's acceptance only while its message is unchanged. `Context.strict` is set at submit of a
campaign_submit or attach request. Pages are fetched only through `tools/public_fetch.fetch`, which
connects to the address it checked.

## Security

Groups under the Connect category: `group_provisioning_user` (wizards, own drafts, review) and
`group_provisioning_manager` (confirm, accept warnings, retry, cap, publish). Company record rules on
every model; users write only draft requests.

Server-owned fields: a person's create drops, and a person's write refuses, `SERVER_FIELDS` on the request
(state, frozen and resolved payload, key, fingerprint, prices, approval, carrier answer), `REGISTRY_FIELDS`
on the brand and campaign (registry id, state, detail, declines) and `SERVER_FIELDS` on the disclosure
(state, frozen text, hash). The server's own steps write them through `sudo()`; no context flag opens them.
A published or retired disclosure takes no person's write. A wizard edits only a plan its user made, or a
manager's, and only while every step is a draft or in review.

## Tests

`tests/common.py` holds `FakeAdapter` (records every call, scripted answers), `RuleFixture` and
`FAILING` (a mutation per rule), and `ProvisioningCase`. Adapters are installed with
`self.adapters(voicetel=...)`; pages with `self.pages(...)`.
