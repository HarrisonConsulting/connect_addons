# Connect PBX for Twilio

`connect_pbx_twilio`

## What it does

Attaches the Connect PBX layer to Twilio routing: callflow prompts, business hours and voicemail boxes, the audio a TwiML body cites, the Twilio numbers, callflows and extensions the audio reachability walk follows, WhatsApp conversation senders, and call park over Twilio conferences.

## Layer and depends

Layer: **Device**. Installs by itself when its dependencies are installed.

Depends on `connect_pbx`, `connect_twilio`.

## Provider code and capabilities

Adds the `park_call` and `retrieve_call` carrier actions for `twilio`.
