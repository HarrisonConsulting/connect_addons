# Connect Module Standard

Every module in this repository follows these rules. A module that departs from one says why in its README. A pull request that adds or changes a module is reviewed against this page. Rules that the code does not meet everywhere yet, such as `connect_secret` fields and the layering check in CI, are the work listed in `docs/ARCHITECTURE.md`; new code meets them from the start.

## 1. Layout

```
connect_<thing>/
├── __init__.py
├── __manifest__.py
├── hooks.py                       # only when the module has hooks; one file
├── controllers/
├── models/
├── security/
│   ├── security.xml
│   └── ir.model.access.csv        # access rules are CSV only
├── data/
├── views/
│   ├── <model>_views.xml
│   └── menus.xml                  # menus load last
├── static/
│   ├── description/{icon.png,index.html}
│   └── src/{transports,components}/
├── tests/
├── migrations/<version>/{pre,post,end}-migrate.py
├── README.md
├── LICENSE
└── NOTICE                         # wherever the code began upstream
```

These folders and files are not used: `controller/`, `service/`, `tools.py`, `doc/`, a module-level `CLAUDE.md`, `mkdocs.yml`.

## 2. Manifest

- `name` is `Connect <Thing>`. It carries no "module", no upstream author and no vendor prefix. A vendor's name is spelled the way the vendor spells it, for example "ElevenLabs".
- `category` is `Phone`.
- `author` is `Harrison Consulting, LLC`. Upstream credit lives in `NOTICE`.
- `website` is `https://www.harrison.consulting`.
- `license` is `Other proprietary`, the closest key Odoo has for the Business Source License.
- `data` loads security, then data, then views, then menus.
- There is no `price`, `currency`, `live_test_url`, `support` or `maintainer` key.
- Every image the manifest lists exists.

## 3. Versioning

- A version is always written `19.0.MAJOR.MINOR.PATCH`.
- A module's version moves only when its schema, its data or a migration changes.
- A module synced from Connect NG follows the version rule of the upstream sync (`scripts/sync-ng-upstream.sh`), so upstream migrations run exactly when they should.
- A migration folder is never at or below a version that an installed database already carries.
- Migration files are spelled `pre-migrate.py`, `post-migrate.py` and `end-migrate.py`. A mapping that crosses modules goes in `end-migrate.py`, which runs after every module in the update has loaded.

## 4. Naming

- Models are `connect.<noun>`.
- A seam implementation method is `_<seam>_<capability>_<code>`, for example `_carrier_hangup_twilio`.
- A step core asks a carrier for is a row in `connect/tools/carrier_contract.py`. Add the row first; every carrier then implements it or answers it in its `carrier_answers.py`.
- A module that joins one carrier to one feature is `connect_<carrier>_<feature>`.
- XML ids are `view_<model>_{form,list,search,kanban}`, `action_<model>` and `menu_<name>`. A module never defines an xmlid in another module's namespace.
- Groups are `connect.group_user`, `connect.group_admin` and `connect.group_webhook`.

## 5. README, LICENSE and NOTICE

`README.md` has these sections, in this order:

1. What it does
2. Layer and depends
3. Provider code and capabilities
4. Setup in Odoo
5. Webhooks
6. Credentials
7. Upstream (Connect NG, or none)

`LICENSE` is the Business Source License 1.1. Its Licensed Work line reads `Harrison Consulting Connect <Thing> (<technical_name>)`, unless the module keeps an upstream licence its README names.

`NOTICE` is present wherever the code began upstream. It names the original author, the release it was copied from and what changed here.

## 6. Source

- Every field that is not `related=` has `help=`, written for the admin who reads it on the form.
- A configuration error is a translated `UserError` in plain words that says what to set and where.
- There is no branch on `release.version_info`, no citation of a ticket, task, plan or phase, and no `console.log`.
- Every `requests` call sets `timeout=`.
- A long cron reports progress with `ir.cron._commit_progress`; nothing calls `cr.commit()` on a request cursor. Production code has no `test_enable` branch.
- A field a webhook looks records up by is indexed.
- The Odoo 19 checklist holds: `list` not `tree`, `invisible=` not `attrs`, `aggregator=`, `type='jsonrpc'`, `group_ids` and `privilege_id`, `Command.*` in XML data, `<t t-name="card">` in kanban, and a `title` on every `fa` icon.

## 7. Layering

- `connect` is the core. It knows no carrier by name.
- Carrier, storage, speech and device modules depend on `connect`.
- Feature and integration modules never depend on a carrier. Code that one feature needs from one carrier lives in an `auto_install` glue module named `connect_<carrier>_<feature>`.
- The one allowed edge between carriers is `connect_byoc` → `connect_twilio`.
- An edge this section does not allow is a defect. `scripts/provider_graph.py` is where the check that fails CI on one lives.

## 8. Security

- A secret is a field declared with `connect_secret=True`. It is write-only and readable by `base.group_system` alone. A computed `<field>_set` flag shows whether a value is saved, and a Remove action clears it.
- A public route authenticates through its carrier's `_auth_method_connect_<code>`. It compares tokens in constant time and fails closed.
- Code never calls `with_user(...).sudo()`.
- Nothing logs a token, a signature or any prefix of either.

## 9. Settings

- `res.config.settings` holds module toggles, grouped as Providers, Devices, Features and Integrations, each with help text that says what installing it does, and a link to the Providers screen.
- `connect.settings` holds policy that applies across carriers.
- Credentials, accounts and the choice of default carrier live on the provider record.

## 10. Tests

- A test class is tagged `('post_install', '-at_install')`.
- A test that needs a live account is tagged `connect_live` and `-standard`, so the standard run never reaches the network.
- Every carrier, storage, speech and device module has one subclass of the shared contract test for its seam. Network access is blocked in every standard test.
- A test file is named for the behaviour it checks, never for the change that added it.
- A test skips only in `setUpClass`, and only when a live credential is missing.
