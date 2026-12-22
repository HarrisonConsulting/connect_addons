# -*- encoding: utf-8 -*-
{
    'name': 'Connect Stripe Payments — Enterprise',
    'version': '19.0.1.0.2',
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Enterprise enhancements for Connect Stripe phone payments: payout reconciliation and fees matching',
    'description': """
Adds enterprise-only enhancements on top of `connect_stripe`:

- Auto-creates a "Stripe Fees" account.reconcile.model on the Stripe receivable
  journal so bank-statement payout lines reconcile cleanly against the configured
  Stripe Fees expense account (handling the ~2.9% + 30¢ deduction Stripe applies
  before payout).

- Ensures the payment.method.line for the Stripe provider has its outstanding
  account set so the in_payment → paid lifecycle works end-to-end after
  Stripe-payout bank reconciliation.

Requires Odoo Enterprise (account_accountant).
    """,
    'depends': [
        'connect_stripe',
        'account_accountant',
    ],
    'data': [
        'security/ir.model.access.csv',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
    'post_init_hook': 'post_init_hook',
}
