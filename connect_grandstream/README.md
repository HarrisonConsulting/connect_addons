# Connect Grandstream

`connect_grandstream`

## What it does

Supplies Grandstream desk phones to Connect endpoints: 16 SIP account slots and 12 line keys per phone, provisioning values from the stored account and registration events back onto it. It opens no connection to the phone.

## Layer and depends

Layer: **Device**.

Depends on `connect_endpoint`.

## Provider code and capabilities

- `grandstream` on `vendor`.

## Setup in Odoo

Choose Grandstream as the vendor on a desk phone under **Connect > Configuration > Telephony > Desk Phones**.

## Webhooks

This module serves no public routes.

## Credentials

This module stores no credentials.

## Upstream

None. Harrison Consulting wrote this module.
