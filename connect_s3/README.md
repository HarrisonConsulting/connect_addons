# Connect S3 Recording Storage

`connect_s3`

## What it does

Stores call recordings and voicemails in S3-compatible object storage instead of the Odoo filestore or the carrier.

## Layer and depends

Layer: **Feature**.

Depends on `connect`, `connect_pbx`.

## Provider code and capabilities

- `s3` on `recording_storage`.

## Setup in Odoo

Choose S3 as recording storage in the Connect settings and enter the bucket, region and keys. The migrate wizard moves existing files in batches.

## Webhooks

This module serves no public routes.

## Credentials

Credential fields this module stores:

- `s3_access_key`
- `s3_secret_key`


## Upstream

None. Harrison Consulting wrote this module.
