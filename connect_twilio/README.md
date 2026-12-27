# Oduist Connect Twilio

`connect_twilio`

## What it does

Places and takes calls, SMS and WhatsApp messages through Twilio: numbers, call flows, extensions, SIP domains, outgoing caller IDs, TwiML applications, WhatsApp senders and templates, and the Twilio browser phone.

## Layer and depends

Layer: **Carrier**.

Depends on `connect`.

## Provider code and capabilities

- `twilio` on `adapter`, `message_provider`, `originate_provider`, `recording_storage`, `rest_provider`, `webrtc_provider`; call controls: add_participant, attended_cancel, attended_complete, attended_start, forward, hold, recording_pause, recording_resume, recording_start, recording_state, recording_stop, resume.

## Setup in Odoo

Enter the account under **Connect > Configuration > Providers > Twilio > Settings**, sync numbers, then point each number at a user, call flow or extension.

## Webhooks

Public routes this module serves (path, type, auth):

- `/twilio/webhook/<string:model_name>/call_action/<int:record_id>` · http · `public`
- `/twilio/webhook/callaction` · http · `public`
- `/twilio/webhook/callflow/<int:flow_id>/gather` · http · `public`
- `/twilio/webhook/callstatus` · http · `public`
- `/twilio/webhook/domain` · http · `public`
- `/twilio/webhook/message` · http · `public`
- `/twilio/webhook/message_status` · http · `public`
- `/twilio/webhook/number` · http · `public`
- `/twilio/webhook/outgoing_callerid` · http · `public`
- `/twilio/webhook/recordingstatus` · http · `public`
- `/twilio/webhook/twiml/<int:twiml_id>` · http · `public`
- `/twilio/webhook/vm_recordingstatus` · http · `public`

## Credentials

Credential fields this module stores:

- `auth_token`
- `aws_access_key_id`
- `aws_secret_access_key`
- `connect_twilio_api_key`
- `connect_twilio_api_secret`
- `connect_twilio_auth_token`
- `password`
- `region_auth_token`
- `twilio_api_key`
- `twilio_api_secret`

System parameters: `connect_twilio.account_sid`, `connect_twilio.api_key`, `connect_twilio.api_secret`, `connect_twilio.auth_token`, `connect_twilio.auto_sync`, `connect_twilio.edge`, `connect_twilio.fetch_call_prices`, `connect_twilio.region`, `connect_twilio.verify_requests`.

## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
