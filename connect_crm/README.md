# Twilio Odoo CRM integration

`connect_crm`

## What it does

Links calls and messages to CRM leads, matches callers to leads by phone, and can create a lead from a call by rules set for incoming and outgoing calls.

## Layer and depends

Layer: **Integration**.

Depends on `crm`, `utm`, `connect`, `connect_pbx`, `connect_twilio`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Choose whether calls create leads, and for whom, in the Connect settings. Calls then appear on each lead.

## Webhooks

This module serves no public routes.

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
