# Connect

`connect`

## What it does

Connect is the communication core: users, calls and their legs, recordings, SMS and WhatsApp messages, favourites, the browser phone and the contact gate that decides who may be called or texted. Carrier modules plug into it; on its own it places no call.

## Layer and depends

Layer: **Core**.

Depends on `base`, `mail`, `contacts`, `sms`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Open **Connect > Configuration > Settings** for cross-carrier policy, and **Connect > Configuration > Telephony > Users** to give people a phone. Install at least one carrier module, such as Connect Twilio or Connect FreeSWITCH, to place and take calls.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect/<string:uid>/` · http · `public`
- `/connect/transcript` · jsonrpc · `public`

## Credentials

Credential fields this module stores:

- `openai_api_key`
- `transcription_token`


## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
