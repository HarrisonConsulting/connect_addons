# Connect ElevenLabs

`connect_elevenlabs`

## What it does

Answers and places calls with ElevenLabs conversational AI agents: syncs agents, voices, tools and prompts, and keeps each conversation's transcript, summary and recording.

## Layer and depends

Layer: **Integration**.

Depends on `connect`, `connect_twilio`, `connect_pbx`, `calendar`, `mail`, `queue_job`.

## Provider code and capabilities

- `elevenlabs` on `transcript_provider`.

## Setup in Odoo

Enter the API key under **Connect > Configuration > ElevenLabs > Settings**, then manage agents under **Connect > AI > AI Agents** and point an extension or number at an agent.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect_elevenlabs/create_event` · jsonrpc · `public`
- `/connect_elevenlabs/get_available_slots` · jsonrpc · `public`
- `/connect_elevenlabs/get_current_date` · jsonrpc · `public`
- `/connect_elevenlabs/get_meetings` · jsonrpc · `public`
- `/connect_elevenlabs/post_call` · http · `public`
- `/connect_elevenlabs/remove_meeting` · jsonrpc · `public`
- `/connect_elevenlabs/transfer` · http · `public`

## Credentials

Credential fields this module stores:

- `elevenlabs_agent_token`
- `elevenlabs_api_key`
- `elevenlabs_post_call_webhook_secret`


## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
