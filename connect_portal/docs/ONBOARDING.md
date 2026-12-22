# Onboarding a Connect Portal Agent

External phone-support agents are **`share=True` portal users with no internal
seat**. The access gate `res.users._can_access_connect_portal()` opens only when
a user is **both**:

1. a member of `group_connect_portal_agent`, **and**
2. linked to a `connect.agent` record.

Manually toggling group membership satisfies (1) but not (2), so the gate stays
closed and the portal shows nothing. The group is also *auto-managed* - its XML
says "do not assign manually". **Always provision through the wizard.**

## The provisioning flow (admin)

1. Backend → **Connect → Settings → Invite Portal Agent**
   (menu `connect_portal.menu_connect_portal_agent_invite`, admin-only).
2. Pick a **Contact that has no internal user**. The wizard refuses to convert an
   existing internal user (that would burn a seat or grant backend access).
3. Confirm the **Login Email**, **Telephony Domain**, and PBX **Username**
   (alphanumeric; auto-suggested).
4. Choose **Queues / Skills / Team** and **Channel Capacity** (voice = 1 by
   default; 0 disables a channel).
5. **Invite Agent.** The wizard, in one transaction:
   - creates (or reuses) a `share=True` portal user - portal group only, no
     `base.group_user`, so it is seat-free;
   - creates the `connect.user` (which auto-creates a voicemail box and grants
     `group_connect_portal_agent` via the `share`-branch of
     `connect.user.manage_group()`);
   - creates the `connect.agent` with `is_portal=True`, wires queues / skills /
     capacity, and voicemail-box membership;
   - emails the `auth_signup` set-password invitation.

After this, `_can_access_connect_portal()` returns True for that user.

## Verifying (you must log in AS the agent)

The portal presence is for the **agent**, not for you the admin. To see it:

1. Open the invitation email's link (or have the agent do so) and set a password.
2. Log in as that user in a **separate browser / incognito window** - not your
   admin session.
3. On any frontend page you will see:
   - the **floating dialer** (bottom-right) - presence + answer/hangup, and a
     button to pop out / open the full console;
   - the **user-menu links** Agent Console and Voicemail.
4. Open the full **Agent Console** (`/connect-portal/console`) - this is the call
   host. Go online with the activity toggle; the softphone registers a Twilio
   Device and shows **Ready**.

## Staying reachable (tell every agent)

The floating dialer on content pages is a **mirror**. The actual phone (the
Twilio device that rings) lives in the **console** — the pop-out window on
desktop, or the console page on mobile. So:

- **Keep the console open.** On desktop, click *Open console* once to pop out the
  phone window and leave it open in a corner; it survives navigation in your main
  tab and rings audibly. If no console is open, the floating pill reads **"Phone
  off"** (a muted slate pill, with a *Go online* button) and **calls cannot ring**.
- **Allow the microphone** when the browser asks, or calls connect with no audio.
- **Allow pop-ups** for this site, or *Open console* silently falls back to
  navigating your current tab to the console page.
- **On mobile** there is no pop-out: you work from the console page itself, and a
  warning appears if you try to navigate away during a live call (which would
  drop it).

## Why you (admin) saw "no presence"

- You are an **internal** user, not a `share` user. The whole path targets
  seatless share users; `manage_group()` does not route internal users into the
  portal group.
- Even in the group, you had **no linked `connect.agent`**, so the gate is closed.
- The presence is rendered **only for the agent**, and only once provisioned.

If you want to test on yourself, provision a throwaway *contact* (no internal
login) through the wizard and log in as that portal user.

## Common pitfalls

| Symptom | Cause | Fix |
|---------|-------|-----|
| 403 / nothing on portal | In group but no `connect.agent` | Re-provision via the wizard (don't hand-edit the group) |
| Wizard error "already has an internal user" | Contact has a seat | Use a contact with no internal login |
| Username rejected | Non-alphanumeric | PBX usernames are alphanumeric only |
| Softphone "offline / not enabled" | No telephony token | Ensure the `connect.user` has `client_enabled` + a valid domain; check Twilio config |
| No telephony domain in wizard | None seeded | Create a `connect.twilio.domain` first |
