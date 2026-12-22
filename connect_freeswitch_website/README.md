# Oduist Connect FreeSWITCH Website

`connect_freeswitch_website`

## What it does

Adds website building blocks that show whether the phone line is open and its opening hours, from the FreeSWITCH schedules.

## Layer and depends

Layer: **Integration**.

Depends on `connect_freeswitch`, `website`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Drag the phone status or opening hours block onto a website page.

## Webhooks

Public routes this module serves (path, type, auth):

- `/freeswitch/schedule/opening_hours/<int:number_id>` · http · `public`
- `/freeswitch/schedule/status/<int:number_id>` · http · `public`

## Credentials

This module stores no credentials.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
