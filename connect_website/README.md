# Connect Website

`connect_website`

## What it does

Adds a talk button to the website that calls an extension from the visitor's browser.

## Layer and depends

Layer: **Integration**.

Depends on `website`, `connect`, `connect_twilio`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Turn on the talk button in the Connect settings and choose the extension and SIP domain it calls.

## Webhooks

Public routes this module serves (path, type, auth):

- `/get_connect_website_button_token` · jsonrpc · `public`
- `/get_connect_website_config` · jsonrpc · `public`

## Credentials

This module stores no credentials.

## Upstream

Oduist's Connect, under Oduist's 2025 terms; see `LICENSE`.
