# -*- coding: utf-8 -*-
"""Post-install hooks for connect_stripe_enterprise.

Sets up account-side plumbing so Stripe charges and bank-statement payouts
reconcile end-to-end:

1. Ensures the Stripe payment.method.line has its outstanding (payment_account_id)
   set. If Odoo's account_payment already created it on provider enable, we
   confirm it; otherwise we backfill from the company's transfer account.

2. Creates a "Stripe Fees" account.reconcile.model on the Stripe receivable
   journal. When the bank statement payout line is matched against the gross
   charges, the fees difference auto-writes to the configured fees expense
   account.
"""

import logging
from odoo import api, SUPERUSER_ID

logger = logging.getLogger(__name__)


def post_init_hook(env_or_cr, registry=None):
    # Odoo 17+ passes env; older passes (cr, registry). Be tolerant.
    if registry is None:
        env = env_or_cr
    else:
        env = api.Environment(env_or_cr, SUPERUSER_ID, {})

    for company in env['res.company'].search([]):
        company_env = env(user=SUPERUSER_ID, context={'allowed_company_ids': [company.id]})
        provider = company_env['connect.settings']._get_odoo_stripe_provider()
        if not provider:
            logger.info(
                'connect_stripe_enterprise post_init: no Stripe provider for %s; skipping.',
                company.name,
            )
            continue
        _ensure_outstanding_account(company_env, provider)
        _ensure_fees_reconcile_model(company_env, provider)


def _ensure_outstanding_account(env, provider):
    """Verify the Stripe payment.method.line has an outstanding account.

    Odoo's account_payment usually sets this on provider enable, but defensive
    backfill catches cases where it was cleared or never set.
    """
    line = env['account.payment.method.line'].search([
        ('payment_provider_id', '=', provider.id),
    ], limit=1)
    if not line:
        logger.warning(
            'No payment.method.line for Stripe provider %s; in_payment→paid will not auto-flip.',
            provider.id,
        )
        return
    if line.payment_account_id:
        return
    transfer = env.company.transfer_account_id
    if transfer:
        line.payment_account_id = transfer.id
        logger.info(
            'Backfilled outstanding account on Stripe payment.method.line %s → %s',
            line.id, transfer.code,
        )


def _ensure_fees_reconcile_model(env, provider):
    """Create a 'Stripe Fees' reconcile.model on the provider's journal."""
    settings = env['connect.settings'].search([], limit=1)
    if settings and settings.stripe_fees_reconcile_model_id:
        return  # Already created.

    journal = provider.journal_id
    if not journal:
        logger.warning('Stripe provider %s has no journal; skipping fees model.', provider.id)
        return

    fees_account = (settings.stripe_fees_account_id if settings else False) \
        or _resolve_default_fees_account(env)
    if not fees_account:
        logger.warning(
            'No Stripe Fees expense account found; the reconcile model will be '
            'created without an account_id and will need manual edit.'
        )

    model = env['account.reconcile.model'].create({
        'name': 'Stripe Fees',
        'sequence': 1,
        'trigger': 'manual',
        'company_id': env.company.id,
        'match_journal_ids': [(6, 0, [journal.id])],
        'match_label': 'contains',
        'match_label_param': 'stripe',
        'line_ids': [(0, 0, {
            'label': 'Stripe processing fee',
            'amount_type': 'percentage',
            'amount_string': '100',  # Whatever's missing on the line — i.e. the fee.
            'account_id': fees_account.id if fees_account else False,
        })],
    })

    if settings:
        settings.stripe_fees_reconcile_model_id = model.id
    logger.info('connect_stripe_enterprise: created reconcile model %s on journal %s',
                model.id, journal.code)


def _resolve_default_fees_account(env):
    """Best-effort lookup of a bank/payment-fees expense account."""
    Account = env['account.account']
    # Try common xmlid hints from chart templates, fall back to first expense
    # account named "Bank Fees" / "Payment Fees" / similar.
    candidates = Account.search([
        ('company_ids', '=', env.company.id),
        ('account_type', '=', 'expense'),
        '|', '|',
        ('name', 'ilike', 'stripe fee'),
        ('name', 'ilike', 'payment fee'),
        ('name', 'ilike', 'bank fee'),
    ], limit=1)
    return candidates or False
