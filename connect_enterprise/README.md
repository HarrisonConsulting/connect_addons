# Connect Enterprise

`connect_enterprise`

## What it does

Adds call features built on Twilio: ringing a known caller's account manager first, a fallback number for unanswered calls, transcription rules and voicemail transcripts, and AI-drafted chatter replies.

Each voicemail shows where its transcription stands. When the transcription route reports whether the audio holds speech, a voicemail with no speech says so and keeps no invented text. Only the route decides that, never the words of the transcript.

## Layer and depends

Layer: **Feature**.

Depends on `connect`, `connect_twilio`, `connect_pbx`, `mail`, `queue_job`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Turn the features on in the Connect settings and on each call flow and user.

## Webhooks

Public routes this module serves (path, type, auth):

- `/twilio/webhook/connect_callflow_ring_contact_manager_action/<int:record_id>` · http · `public`

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
