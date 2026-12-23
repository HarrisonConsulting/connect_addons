# -*- coding: utf-8 -*-
"""A call's place in a clustering, with what the service metrics group by."""
from odoo import fields, models

WEEKDAYS = [('0', 'Monday'), ('1', 'Tuesday'), ('2', 'Wednesday'), ('3', 'Thursday'),
            ('4', 'Friday'), ('5', 'Saturday'), ('6', 'Sunday')]


class ClusterMember(models.Model):
    _name = 'connect.learning.cluster.member'
    _description = 'Connect clustered call'
    _order = 'cluster_id, distance, id'
    _rec_name = 'call_id'

    cluster_id = fields.Many2one(
        'connect.learning.cluster', required=True, index=True, ondelete='cascade',
        help='Cluster the call is in.')
    run_id = fields.Many2one(
        related='cluster_id.run_id', store=True, index=True, help='Clustering that placed it.')
    call_id = fields.Many2one(
        'connect.call', required=True, index=True, ondelete='cascade', help='The call.')
    distance = fields.Float(
        aggregator='avg', help='How far the call is from the centre of its cluster.')
    duration = fields.Integer(
        related='call_id.duration', store=True, string='Seconds', aggregator='avg',
        help='Length of the call in seconds.')
    direction = fields.Char(
        related='call_id.direction', store=True, help='Whether the call came in or went out.')
    outcome = fields.Char(help='How the call ended.')
    hour = fields.Integer(
        aggregator=False, help="Hour of the day the call started, in the company's time zone.")
    weekday = fields.Selection(WEEKDAYS, help='Day of the week the call started.')
    answered = fields.Boolean(help='Whether the call was answered.')
    voicemail = fields.Boolean(help='Whether the caller left a voicemail.')
    voicemail_stage = fields.Char(
        help='Handling stage of the voicemail when the calls were clustered.')
    has_ticket = fields.Boolean(help='Whether a ticket is linked to the call.')
    queued = fields.Boolean(help='Whether the call went through a queue.')
    queue_name = fields.Char('Queue', help='Queue the call waited in.')
    wait_seconds = fields.Integer(aggregator='avg', help='Seconds the caller waited in the queue.')
    abandoned = fields.Boolean(help='Whether the caller left the queue before an agent took the call.')
    company_id = fields.Many2one(
        related='cluster_id.company_id', store=True, help='Company of the clustering.')
