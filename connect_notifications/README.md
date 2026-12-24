# Connect Notifications

`connect_notifications`

## What it does

Lets each internal user get their Odoo notifications and calendar reminders as short text messages, sent through whichever Connect messaging carrier is installed. A queue records every text and its state. An unknown outcome is never sent again by itself, so no one is texted twice by accident.

## Layer and depends

Layer: **Feature**.

Depends on `connect`, `mail`, `calendar`.

## Provider code and capabilities

This module ships no carrier. It sends through `connect.message.send`, so the contact gate decides every text and the installed carrier delivers it.

## Setup in Odoo

Install a Connect messaging carrier and make sure it can send. In Settings, under Connect, set **Notification Sender**, the number texts are sent from. Nothing is sent while it is empty.

Each user turns texts on in their own preferences, next to Notification:

- **Text Me**: Never, Direct messages and mentions, or Every notification. Under Direct messages and mentions, a user is texted for one-to-one conversations and for messages that name them, not for messages they only follow.
- **Text To**: the number the texts go to. Leave it empty to use the phone number on your contact.
- **Text My Reminders**: also text the reminders of calendar events you attend.

The inbox and email setting is not changed. A user's own messages, empty tracking notes and Odoo's own texts are never texted. **Connect > Configuration > Technical > Notification Texts** lists every text: queued, sent, outcome unknown, failed or skipped.

## Webhooks

This module serves no public routes.

## Credentials

This module stores no credentials.

## Upstream

None. Harrison Consulting wrote this module.
