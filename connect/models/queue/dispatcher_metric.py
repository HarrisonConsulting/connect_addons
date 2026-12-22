# -*- coding: utf-8 -*-
"""connect.dispatcher.metric — append-only dispatcher metrics.

Per-minute aggregation written by health._cron_dispatch_metrics. Operators
view trends via an admin pivot (views/health.xml) without log archeology.

Buckets: bucket_at (minute), bucket_hour, bucket_day for pivot grouping.
"""

from odoo import api, fields, models


class ConnectDispatcherMetric(models.Model):
    _name = 'connect.dispatcher.metric'
    _description = 'Dispatcher Metric Snapshot'
    _order = 'bucket_at desc'
    _rec_name = 'bucket_at'

    bucket_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True,
        help='Minute-aligned bucket timestamp.',
    )
    bucket_hour = fields.Datetime(
        compute='_compute_buckets', store=True, index=True,
    )
    bucket_day = fields.Date(
        compute='_compute_buckets', store=True, index=True,
    )

    pending_count = fields.Integer(aggregator='avg')
    offered_count = fields.Integer(aggregator='avg')
    accepted_1h = fields.Integer(aggregator='sum')
    declined_1h = fields.Integer(aggregator='sum')
    timed_out_1h = fields.Integer(
        aggregator='sum',
        help='Offers where the agent endpoint rang and timeout_at elapsed.')
    unreachable_1h = fields.Integer(
        aggregator='sum',
        help='Offers whose agent leg died inside the queue\'s unreachable '
             'grace window — the endpoint never rang. Split out of '
             'timed_out_1h in 1.10.0; buckets written before that date '
             'report 0 here and carry these rows in timed_out_1h.')
    avg_offer_to_accept_ms = fields.Integer(aggregator='avg')
    p95_dispatch_latency_ms = fields.Integer(aggregator='avg')
    aging_boost_avg = fields.Integer(
        aggregator='avg',
        help='Mean aging boost across pending tasks. A high value '
             'indicates queue stagnation.',
    )
    overflow_dispatches_1h = fields.Integer(
        aggregator='sum',
        help='Count of cross-queue overflow dispatches in last hour.',
    )
    interflow_moves_1h = fields.Integer(
        aggregator='sum',
        help='Count of interflow queue moves in last hour.',
    )
    rules_evaluated_per_minute = fields.Integer(
        aggregator='avg',
        help='Workflow engine throughput.',
    )

    ewt_avg_seconds_5m = fields.Integer(
        aggregator='avg',
        help='Average EWT across all queues over the last 5 minutes.',
    )
    sl_attainment_1h = fields.Float(
        aggregator='avg',
        help='Aggregate SL attainment percentage over the last hour, '
             'across enabled targets.',
    )
    callback_offers_extended_1h = fields.Integer(
        aggregator='sum',
        help='Count of tasks marked callback_offer_eligible in last hour.',
    )
    supervisor_actions_monitor_1d = fields.Integer(
        aggregator='sum',
        help='Supervisor monitor actions in the last day.',
    )
    supervisor_actions_coach_1d = fields.Integer(
        aggregator='sum',
        help='Supervisor coach actions in the last day.',
    )
    supervisor_actions_barge_1d = fields.Integer(
        aggregator='sum',
        help='Supervisor barge actions in the last day.',
    )

    @api.depends('bucket_at')
    def _compute_buckets(self):
        for rec in self:
            if rec.bucket_at:
                rec.bucket_hour = rec.bucket_at.replace(
                    minute=0, second=0, microsecond=0)
                rec.bucket_day = rec.bucket_at.date()
            else:
                rec.bucket_hour = False
                rec.bucket_day = False
