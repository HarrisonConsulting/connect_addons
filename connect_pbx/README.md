# Connect PBX

`connect_pbx`

## What it does

Everything a call says and keeps: the audio library and text-to-speech voices, voicemail boxes and stages, call parking, message conversations, business-hours schedules and the in-app documentation.

## Layer and depends

Layer: **Device**. Installs by itself with `connect`, whatever the carrier: the queue reads its prompts and wait music from the audio fields declared here, and its voicemail inbox lists every carrier's voicemail calls.

Depends on `connect`. `connect_pbx_twilio` attaches it to Twilio routing and installs by itself when `connect_twilio` is present.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Manage audio and voicemail under **Connect > Configuration > Audio & Voicemail**, parking under **Connect > Configuration > Telephony > Park Slots**, and read conversations under **Connect > Messages**.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect/audio/utterance/<int:utterance_id>` · http · `connect_audio`

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
