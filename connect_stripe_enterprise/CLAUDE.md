# CLAUDE.md - connect_stripe_enterprise

**Module**: `connect_stripe_enterprise`
**Version**: 19.0.1.0.0
**License**: OPL-1
**Repository**: connect_addons/connect_stripe_enterprise/

---

## Purpose

Enterprise-only accounting plumbing on top of [`connect_stripe`](../../connect_addons/connect_stripe/). Sets up the bank-statement reconciliation pieces needed for `in_payment → paid` to auto-flip when Stripe's payout lands.

Without this module, `connect_stripe` works fully on community — it captures cards, charges via Stripe, posts payments, reconciles invoices. What enterprise adds is the second leg: matching Stripe's lump-sum bank payout against the constituent charges and the fees delta.

## What runs at install

`post_init_hook` in `post_init.py`:

1. For each company with a configured Stripe `payment.provider`:
   - Backfills `payment.method.line.payment_account_id` from the company's transfer account if it's not already set.
   - Creates an `account.reconcile.model` named **"Stripe Fees"** on the Stripe journal, scoped to journal lines whose label contains "stripe". The model has one `line_id` that writes the difference (whatever's missing from the matched line) to the configured fees expense account.

The hook is idempotent — it skips already-set outstanding accounts and looks for an existing reconcile model via `connect.settings.stripe_fees_reconcile_model_id`.

## Key Models

| Model | Description | Key Fields |
|-------|-------------|------------|
| `connect.settings` (inherit) | Persists which expense account the fees writeoff hits and the auto-created reconcile model | `stripe_fees_account_id`, `stripe_fees_reconcile_model_id` |

## Dependencies

| Module | Why |
|--------|-----|
| `connect_stripe` | What this module enhances |
| `account_accountant` | Provides `account.reconcile.model`, bank-statement matching UX, the `in_payment` state machinery |

## Development

```bash
odoo-bin shell -c <conf> -d <db>
>>> env['account.reconcile.model'].search([('name','=','Stripe Fees')])
>>> env['connect.settings'].search([], limit=1).stripe_fees_reconcile_model_id
```

## References

- Community module CLAUDE.md: ../connect_stripe/CLAUDE.md
- Odoo Enterprise account_accountant: enterprise/account_accountant/
