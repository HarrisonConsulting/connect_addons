# Connect Elevenlabs Sale

`connect_elevenlabs_sale`

## What it does

Gives ElevenLabs agents tools to find products, create customers and place or read sales orders during a call.

## Layer and depends

Layer: **Integration**.

Depends on `connect_elevenlabs`, `sale_management`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Install it beside Connect ElevenLabs and Sales, then add the sales tools to an agent.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect_elevenlabs_sale/create_order` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_sale/create_partner` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_sale/get_order` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_sale/get_orders` · jsonrpc · `connect_elevenlabs_tool`
- `/connect_elevenlabs_sale/get_products` · jsonrpc · `connect_elevenlabs_tool`

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
