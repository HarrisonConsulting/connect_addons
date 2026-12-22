# -*- coding: utf-8 -*-
"""connect.supervisor.audit — append-only supervisor action audit.

Every monitor / coach / barge action is captured here with the
supervisor identity, the agent whose call was joined, the task, the
action type, and started_at/ended_at timestamps. Open rows (no
``ended_at``) are surfaced by the health check; rows open > 4h fire a
WARNING (orphaned supervisor leg).

Append-only: rows are never written back except to set ``ended_at``
when the supervisor leg hangs up.
"""

import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class ConnectSupervisorAudit(models.Model):
    _name = 'connect.supervisor.audit'
    _description = 'Supervisor Action Audit'
    _order = 'started_at desc, id desc'
    _rec_name = 'supervisor_id'

    supervisor_id = fields.Many2one(
        'connect.agent', required=True, index=True, ondelete='restrict',
        help='Supervisor agent who performed the action.')
    agent_id = fields.Many2one(
        'connect.agent', required=True, index=True, ondelete='restrict',
        help='Agent whose call was monitored / coached / barged.')
    task_id = fields.Many2one(
        'connect.task', required=True, index=True, ondelete='restrict',
        help='Task whose conference the supervisor joined.')
    action = fields.Selection(
        [('monitor', 'Monitor'),
         ('coach', 'Coach'),
         ('barge', 'Barge')],
        required=True, index=True)
    started_at = fields.Datetime(
        required=True, default=fields.Datetime.now, index=True)
    ended_at = fields.Datetime(
        index=True,
        help='Set when the supervisor leg hangs up. NULL = action open.')
    duration_seconds = fields.Integer(
        compute='_compute_duration_seconds', store=True,
        aggregator='sum',
        help='ended_at - started_at, in seconds.')
    supervisor_call_sid = fields.Char(
        index=True,
        help='carrier call reference for the supervisor leg.')
    # Chat coach opens a side-channel Conversation. Track its SID so
    # close_open_audit can delete the side conversation instead of
    # leaving an orphan visible in the carrier console.
    side_conversation_sid = fields.Char(
        index=True,
        help='carrier conversation reference for chat-coach side channel '
             '(supervisor <-> agent only). Deleted on close_open_audit.')
    notes = fields.Text()

    # Partial UNIQUE index catches a double-clicked supervisor action. Two
    # participant.create() calls for the same (supervisor, task, action)
    # cannot both leave open audit rows — the second one fires before
    # reaching carrier. Uses plain btree, no btree_gist required.
    # Precedent: /mnt/odoo/19.0/odoo/addons/product/models/product_product.py:112
    _audit_uniq_open = models.UniqueIndex(
        '(supervisor_id, task_id, action) WHERE ended_at IS NULL',
    )

    @api.depends('started_at', 'ended_at')
    def _compute_duration_seconds(self):
        for rec in self:
            if rec.ended_at and rec.started_at:
                delta = (rec.ended_at - rec.started_at).total_seconds()
                rec.duration_seconds = int(delta)
            else:
                rec.duration_seconds = 0

    @api.model
    def close_open_audit(self, supervisor_call_sid):
        """Close the open audit row identified by the supervisor's CallSid.

        Called from the channel-status / hangup hook when the supervisor
        leg terminates. Idempotent: returns silently if no row matches
        or the row is already closed.

        When the row carries a ``side_conversation_sid`` (chat coach), the
        carrier that opened the side conversation closes it.
        """
        if not supervisor_call_sid:
            return False
        rec = self.search([
            ('supervisor_call_sid', '=', supervisor_call_sid),
            ('ended_at', '=', False),
        ], limit=1)
        if not rec:
            return False
        rec.write({'ended_at': fields.Datetime.now()})
        if rec.side_conversation_sid:
            rec._close_side_channel()
        _logger.info(
            '[supervisor] event=supervisor_action_end '
            'audit_id=%s action=%s supervisor_id=%s agent_id=%s '
            'task_id=%s duration_sec=%s',
            rec.id, rec.action, rec.supervisor_id.id, rec.agent_id.id,
            rec.task_id.id, rec.duration_seconds)
        return rec

    def _close_side_channel(self):
        """Close the chat-coach side conversation; the carrier that opened it overrides."""
        return False
