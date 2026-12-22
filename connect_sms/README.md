# Connect SMS Bridge

`connect_sms`

## What it does

Bridges Connect Twilio with Odoo's own SMS pipeline: credentials and numbers sync to `sms_twilio`, so chatter SMS and SMS marketing send through the Connect Twilio account.

## Layer and depends

Layer: **Feature**. Installs by itself when its dependencies are installed.

Depends on `connect`, `connect_twilio`, `sms_twilio`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Installs by itself beside Connect Twilio and Twilio SMS. Numbers and credentials follow the Connect Twilio settings.

## Webhooks

This module serves no public routes.

## Credentials

This module stores no credentials.

## Upstream

None. Harrison Consulting wrote this module.
