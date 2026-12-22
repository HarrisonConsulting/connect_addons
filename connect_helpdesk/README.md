# Connect Odoo Helpdesk module

`connect_helpdesk`

## What it does

Links calls to helpdesk tickets and matches callers to tickets by phone.

## Layer and depends

Layer: **Integration**.

Depends on `helpdesk`, `connect`, `connect_pbx`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Install it beside Helpdesk. Calls then appear on each ticket.

## Webhooks

This module serves no public routes.

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
