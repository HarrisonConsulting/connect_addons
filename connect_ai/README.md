# Connect AI

`connect_ai`

## What it does

Asks an AI model questions about Odoo data. A query combines a prompt with records from chosen data sources and keeps the answer and its cost.

## Layer and depends

Layer: **Feature**.

Depends on `connect`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Define data sources under **Connect > Configuration > AI Queries > Query Sources** and prompts under **Query Prompt**, then ask under **Connect > AI > Queries**.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect/query_result/` · jsonrpc · `public`

## Credentials

Credential fields this module stores:

- `token`


## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
