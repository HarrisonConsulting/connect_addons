# Connect Learning

`connect_learning`

## What it does

Trains small classifiers inside your own database. The first finds card data in transcripts and masks it, on top of the rule detector in Connect. It only adds redactions. Reviewers correct it, a gate decides which version is used, and a resumable run applies that version to calls already stored.

## Layer and depends

Layer: **Feature**.

Depends on `connect`, `queue_job` and the `numpy` Python package.

## Provider code and capabilities

None. It works with any carrier.

## Setup in Odoo

Installing queues the training of a first version from synthetic calls. Settings under Connect control whether it is used, whether it may learn from your own calls (off until you turn it on), and the gate it must pass. Grant the Connect Learning groups to the people who review and manage it.

## Webhooks

This module serves no public routes.

## Credentials

This module stores no credentials.

## Upstream

None. Harrison Consulting wrote this module.
