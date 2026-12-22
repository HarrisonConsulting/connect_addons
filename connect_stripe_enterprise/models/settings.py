# -*- coding: utf-8 -*-

import logging

from odoo import fields, models

logger = logging.getLogger(__name__)


class ConnectStripeEnterpriseSettings(models.Model):
    _inherit = 'connect.settings'

    stripe_fees_account_id = fields.Many2one(
        'account.account',
        string='Stripe Fees Account',
        help=(
            'Expense account used when reconciling Stripe payouts to bank statements. '
            'The "Stripe Fees" reconcile model writes the difference between the gross '
            'charge and the net payout to this account.'
        ),
    )
    stripe_fees_reconcile_model_id = fields.Many2one(
        'account.reconcile.model',
        string='Stripe Fees Reconcile Model',
        readonly=True,
        help='Auto-created on module install. Edit under Accounting → Configuration → Reconciliation Models.',
    )
