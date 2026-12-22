# Twilio BYOC

`connect_byoc`

## What it does

Brings your own carrier into Twilio: calls arrive from and leave through your SIP trunk while Twilio handles routing.

## Layer and depends

Layer: **Carrier**.

Depends on `connect`, `connect_twilio`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Add the trunk under **Connect > Configuration > BYOC > Carriers**, then decide which dialled numbers use it under **Outgoing Rules**.

## Webhooks

This module serves no public routes.

## Credentials

Credential fields this module stores:

- `sip_password`


## Upstream

Oduist's Connect, under Oduist's 2025 terms; see `LICENSE`.
