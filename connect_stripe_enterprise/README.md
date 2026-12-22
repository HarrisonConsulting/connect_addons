# Connect Stripe Payments — Enterprise

Enterprise enhancements for [`connect_stripe`](../../connect_addons/connect_stripe/). Adds the accounting plumbing that makes `in_payment → paid` flip automatically once your Stripe payout lands on the bank statement.

## What this module adds

| Capability | Why it matters |
|---|---|
| **"Stripe Fees" reconcile model** | Auto-created on the Stripe receivable journal so bank-statement payout lines reconcile cleanly against your Stripe Fees expense account. Handles the ~2.9% + 30¢ deduction Stripe applies before payout. |
| **Outstanding account backfill** | Defensively ensures the Stripe `payment.method.line.payment_account_id` is set, so the `in_payment → paid` lifecycle works end-to-end after bank reconciliation. |

## Roadmap

- Stripe payout sync (cron pulling `stripe.Payout.list()` and auto-matching against bank statement lines).
- Phone-payments dashboard (today's charges, settled vs. pending payouts, dispute alerts).

## Why split from `connect_stripe`?

The community module works on its own — it captures cards, charges via Stripe, posts `account.payment`, and reconciles invoices. What it can't do without Odoo Enterprise (`account_accountant`) is the second leg of the journey: matching Stripe's bank payout against the bunch of charges that made it up, and writing the fee delta to an expense account. That requires `account.reconcile.model` and the bank-statement matching UX, which are enterprise features.

## Configuration

After install:

1. *Connect → Settings → Stripe*: pick a **Stripe Fees Account** (e.g. an expense account named "Stripe Processing Fees"). The post-init hook tries to find one automatically; set it manually if the heuristic missed.
2. The post-init hook will have created an `account.reconcile.model` named **"Stripe Fees"** on the Stripe journal. Review it under *Accounting → Configuration → Reconciliation Models*.
3. When importing your Stripe-payout bank statement, use the "Stripe Fees" model to match the payout line against the underlying charges; the fee delta is written to the configured account.

## Requirements

- Odoo Enterprise (`account_accountant`)
- `connect_stripe` configured and working
