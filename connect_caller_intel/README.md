# Connect Caller Intel

`connect_caller_intel`

## What it does

Identifies inbound callers and raises spam and spoof signals. Every mark names the source that reported it and how to clear it. Free sources are on by default; paid sources stay off until an administrator accepts the cost.

## Layer and depends

Layer: **Feature**.

Depends on `connect`, `connect_twilio`, `queue_job`, `portal`.

## Provider code and capabilities

This module registers no provider code.

## Setup in Odoo

Review sources under **Connect > Configuration > Caller Intel > Sources**, and list your own numbers under **Our Numbers** to watch their reputation.

## Webhooks

This module serves no public routes.

## Credentials

Credential fields this module stores:

- `caller_intel_google_places_api_key`
- `caller_intel_ipqs_api_key`
- `caller_intel_telnyx_api_key`
- `caller_intel_trestle_api_key`

System parameters: `connect_caller_intel.google_places_api_key`, `connect_caller_intel.ipqs_api_key`, `connect_caller_intel.ipqs_mark_from`, `connect_caller_intel.telnyx_api_key`, `connect_caller_intel.threshold_burst_calls`, `connect_caller_intel.threshold_mark_reports`, `connect_caller_intel.threshold_spam_score`, `connect_caller_intel.trestle_api_key`.

## Upstream

None. Harrison Consulting wrote this module.
