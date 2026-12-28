# CLAUDE.md - connect_portal

**Module**: `connect_portal`
**Version**: 19.0.1.0.0
**License**: OPL-1

---

## Purpose

Lets external (`share=True`) portal users act as Connect telephony agents —
take queue calls, handle chat/email/SMS, and work voicemail — without
consuming internal Odoo seats. Twofold: it establishes a reusable **portal
framework** (controller base, OWL shell, data-scoping mixin) and delivers the
external-agent product as that framework's first consumer.

This is the **remote-agent/call-center workspace**, not customer self-service.
Ordinary customers receive read-only access to their own calls, recordings,
voicemails, and transcripts through core `connect` at `/my/calls` when the
global Customer Call Portal setting is enabled.

## Architecture

The Connect queue engine (`connect_enqueue`) already routes, offers, and
reserves work for any `res.users` with no internal-user assumption. The gaps
this module closes are presentation + a security boundary, not engine logic:

- **Access gate**: `res.users._can_access_connect_portal()` (portal group +
  linked `connect.agent`) is the single source of truth, enforced server-side
  on every route via `@portal_route_guard`.
- **Data scoping**: portal jsonrpc handlers `sudo()` then filter through
  `_portal_base_domain()` (the `portal.scope.mixin`) — the gate decides *who*,
  the domain decides *which rows*. Never a bare `search([])`.
- **Shared components**: the agent UI (`ActivityToggle`, `WorkConsole`,
  `ChatPanel`, `EmailPanel`) lives in `connect_enqueue/static/src/core/common/`
  and compiles into both `web.assets_backend` (backend softphone) and
  `web.assets_frontend` (this module's portal console) — authored once.
- **Softphone**: a dedicated minimal `PortalSoftphone` (Twilio Device:
  register / accept / hang-up / mute) on the widened
  `connect.user.get_client_token()`. It loads the scripts the agent's provider
  names through `connect.user._softphone_scripts()`, returned with the token,
  so this module names no provider file. Audio only — the reservation lifecycle
  stays with the WorkConsole + dispatcher (no parallel state machine).

Domain relaxations (`connect.user.user`, `voicemail_box.member_ids`,
`call.voicemail_assignee_ids` → `[]`) are field overrides here; core `connect`
is untouched. Group assignment branches on `user.share` in
`connect.user.manage_group` (share → portal group; internal → core behavior).

## Key Models

| Model | Description | Key Fields |
|-------|-------------|------------|
| `portal.scope.mixin` | Reusable sudo+domain scoping helper (AbstractModel) | `_portal_base_domain`, `_portal_scoped_search/_count/_get` |
| `connect.portal.agent.invite` | Backend wizard to provision an external agent (TransientModel) | `partner_id`, `domain_id`, `username`, `queue_ids`, `skill_ids`, `team_id`, `cap_*` |
| `res.users` (ext) | Adds the access gate | `_can_access_connect_portal()` |
| `connect.agent` (ext) | Flags external agents | `is_portal` |
| `connect.user` (ext) | Domain relax + branched group + token widen | `user` (domain `[]`), `manage_group`, `_can_issue_client_token` |
| `connect.call` (ext) | Voicemail scoping | `_portal_base_domain` (member boxes) |

## API Endpoints

All gated by `@portal_route_guard` (`_can_access_connect_portal`).

| Method | Path | Purpose |
|--------|------|---------|
| GET (http) | `/connect-portal/console` | Agent console page (presence + work + softphone + messages) |
| GET (http) | `/connect-portal/voicemail` | Voicemail list page |
| GET (http) | `/connect-portal/voicemail/<id>` | Voicemail detail page |
| GET (http) | `/connect-portal/voicemail/audio/<id>` | Stream voicemail audio, authorized by box membership (404 if out of scope) |
| jsonrpc | `/connect-portal/agent/context` | Agent name + mailbox config |
| jsonrpc | `/connect-portal/voicemail/list` | Member-box voicemails (paginated) |
| jsonrpc | `/connect-portal/voicemail/get` | Single voicemail (scoped) |
| jsonrpc | `/connect-portal/voicemail/update` | Set stage / self-assign |
| jsonrpc | `/connect-portal/mailbox/config` | Toggle email-to-voicemail |
| jsonrpc | `/connect-portal/softphone/token` | Mint the agent's softphone credential, with the scripts its provider loads (gated) |

Reused unchanged from `connect_enqueue` (already `auth='user'`): `/connect_enqueue/agent/*`, `/connect_enqueue/work/*`, `/connect_enqueue/chat/*`, `/connect_enqueue/email/*`.

## Security Groups

| Group | XML ID | Access |
|-------|--------|--------|
| Portal Agent | `connect_portal.group_connect_portal_agent` | Read on agent/queue/skill/capacity/activity/task/reservation/voicemail_box/call/stage; self-scoped record rules; no backend access (no `base.group_user`, no `group_connect_user`) |

## JavaScript Components

`web.assets_frontend`, mounted via the `public_components` registry on
`website.layout` pages:
- `PortalShell` (framework primitive: topbar nav + logout + content slot)
- `VoicemailManager`, `VoicemailDetail`
- `PortalConsole` → composes the shared `ActivityToggle` / `WorkConsole` /
  `ChatPanel` / `EmailPanel` + `PortalSoftphone`
- `FloatingDialer` → the always-on compact mirror, auto-mounted into
  `portal.frontend_layout`'s `#wrapwrap` on every frontend page (gated by
  `_can_access_connect_portal()`, suppressed on `/connect-portal/*`)

### Floating dialer (CTI coordination)

The agent's phone follows them across the whole frontend. Because a full page
reload destroys a live WebRTC call, the call is hosted in ONE persistent context
and every other page mirrors it:

- **`CtiBus`** (`components/cti/cti_bus.js`) — framework-neutral leader election
  over `BroadcastChannel` + a `localStorage` heartbeat. Keys are namespaced per
  `session.uid` (origin-scoped storage is not session-scoped — see the shared-
  profile security note below). A stalled leader that another peer supersedes
  **demotes itself** so two Twilio Devices never coexist. Unit-tested in
  isolation (`static/tests/cti_bus.test.js`; logic also checked under Node).
- **`PortalSoftphone`** is CTI-aware: **host mode** (elected leader, `canHost`)
  owns the one Twilio Device; **mirror mode** reflects the leader's broadcast
  state and relays accept/reject/hangup/mute. The console passes `canHost=true`;
  the floating widget passes `canHost=false`. Same component, both roles — DRY.
- **`FloatingDialer`** is pure chrome around a mirror-mode softphone: a
  collapsible pill (status by text + color, not color alone), auto-expand + ring
  on an incoming call, and *Open console* / *Go online* which pops out the
  console window (desktop) or navigates in-tab (mobile). The softphone is always
  mounted (hidden via CSS when collapsed) so the bus runs continuously.
- **Host = the console**: a pop-out window (`/connect-portal/console?window=1`)
  on desktop, the in-tab console on mobile. A `beforeunload` guard warns before a
  reload drops a live call.

> **Security**: `BroadcastChannel`/`localStorage` are per-origin, not
> per-session. The per-`uid` key namespace prevents one agent's mirror, on a
> shared browser profile, from relaying call-control to another agent's Twilio
> identity.

## Dependencies

| Module | Why |
|--------|-----|
| `connect` | Core telephony identity, voicemail, audio, token |
| `connect_enqueue` | Queue engine, agent/work/chat/email controllers, shared components |
| `portal` | Portal user infrastructure, `portal.user_dropdown` |
| `website` | `website.layout` for full-bleed OWL pages |


Note: `connect`'s runtime deps (`twilio`, `samplerate`, `numpy`,
`phonenumbers`) must be in the active venv.

## Scope

Provisioning, voicemail portal, agent console, softphone, message panels, the
security boundary, and the **always-on floating dialer** (CTI leader election,
host pop-out window, mirror widget on every frontend page). See
`docs/ONBOARDING.md` for provisioning an agent. Voicemail PIN gating does not
exist (no model field for it) and there is no work/unread badge on the
floating widget.
