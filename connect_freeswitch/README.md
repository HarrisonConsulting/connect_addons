# Oduist Connect FreeSWITCH

`connect_freeswitch`

## What it does

Runs calls on your own FreeSWITCH server: extensions, call flows, queues, parking, gateways, outgoing routes, endpoints and the browser phone, all served to FreeSWITCH from Odoo.

## Layer and depends

Layer: **Carrier**.

Depends on `connect`, `web`.

## Provider code and capabilities

- `freeswitch` on `originate_provider`; call controls: every step it takes or answers is in `carrier_answers.py` and `python3 scripts/carrier_matrix.py`.

## Setup in Odoo

Open **Connect > Configuration > Providers > FreeSWITCH > Settings**, enter the server address and webhook token, add a SIP gateway and outgoing route, then give users extensions and endpoints.

## Webhooks

Public routes this module serves (path, type, auth):

- `/freeswitch/firewall/api/applied` · http · `none`
- `/freeswitch/firewall/api/blacklist` · http · `none`
- `/freeswitch/firewall/api/config` · http · `none`
- `/freeswitch/firewall/api/event` · http · `none`
- `/freeswitch/firewall/api/heartbeat` · http · `none`
- `/freeswitch/firewall/api/whitelist` · http · `none`
- `/freeswitch/webhook/cdr` · http · `public`
- `/freeswitch/webhook/parking` · http · `none`
- `/freeswitch/webhook/recording/<string:token>/<string:filename>` · http · `none`
- `/freeswitch/webhook/voicemail/<string:token>/<string:filename>` · http · `none`
- `/freeswitch/xml` · http · `none`

## Credentials

Credential fields this module stores:

- `auth_password`
- `firewall_service_token`
- `freeswitch_webhook_token`
- `freeswitch_xmlrpc_password`
- `password`
- `webrtc_password`


## Upstream

Derives from Oduist's Connect. `NOTICE` names the release it was copied from; upstream changes are pulled with `scripts/sync-ng-upstream.sh`.
