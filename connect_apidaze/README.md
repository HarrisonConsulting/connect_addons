# Connect APIdaze

`connect_apidaze`

## What it does

Places and takes calls through APIdaze. Pressing Call rings the person's own SIP phone first, then the number dialled; calls to your numbers ring the person assigned.

## Layer and depends

Layer: **Carrier**.

Depends on `connect`.

## Provider code and capabilities

- `apidaze` on `adapter`, `originate_provider`; call controls: every step it takes or answers is in `carrier_answers.py` and `python3 scripts/carrier_matrix.py`.

## Setup in Odoo

Open **Connect > Configuration > Providers > APIdaze > Applications** and run **Set up calling**. It saves the API key, reads your numbers and turns calling on last. Approve each person's phone under **Endpoints**.

## Webhooks

Public routes this module serves (path, type, auth):

- `/connect_apidaze/xml/<int:config_id>/<string:bearer>` · http · `public`

## Credentials

Credential fields this module stores:

- `apidaze_api_key_input`
- `apidaze_secret_input`
- `token_hash`


## Upstream

None. Harrison Consulting wrote this module.
