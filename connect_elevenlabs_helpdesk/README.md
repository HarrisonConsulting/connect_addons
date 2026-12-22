# Connect Elevenlabs Helpdesk

`connect_elevenlabs_helpdesk`

## What it does

Gives ElevenLabs agents tools to create, find, read and update helpdesk tickets during a call.

## Layer and depends

Layer: **Integration**.

Depends on `connect_elevenlabs`, `connect_helpdesk`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Install it beside Connect ElevenLabs and Helpdesk, then add the helpdesk tools to an agent.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect_elevenlabs_helpdesk/create_ticket` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_helpdesk/fetch_ticket` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_helpdesk/search_tickets` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_helpdesk/ticket_activity` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_helpdesk/update_ticket` · jsonrpc · `connect_elevenlabs_tool`

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
