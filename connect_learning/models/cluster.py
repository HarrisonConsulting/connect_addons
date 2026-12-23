# -*- coding: utf-8 -*-
"""One group of similar calls."""
from odoo import fields, models


class Cluster(models.Model):
    _name = 'connect.learning.cluster'
    _description = 'Connect call cluster'
    _order = 'run_id desc, sequence, id'

    name = fields.Char(required=True, help='Proposed from the words said most in it. Edit it freely.')
    run_id = fields.Many2one(
        'connect.learning.cluster.run', required=True, readonly=True, index=True, ondelete='cascade',
        help='Clustering that found it.')
    is_latest = fields.Boolean(
        related='run_id.is_latest', help='Whether it belongs to the newest clustering.')
    sequence = fields.Integer(readonly=True, help='Rank by number of calls.')
    size = fields.Integer('Calls', readonly=True, help='Calls in the cluster.')
    share = fields.Float(readonly=True, digits=(4, 3), help='Share of the clustered calls.')
    median_duration = fields.Float(
        'Median seconds', readonly=True, aggregator='avg', help='Middle call length in seconds.')
    answered_share = fields.Float(
        readonly=True, digits=(4, 3), aggregator='avg', help='Share of its calls that were answered.')
    voicemail_share = fields.Float(
        readonly=True, digits=(4, 3), aggregator='avg', help='Share of its calls that left a voicemail.')
    top_outcome = fields.Char(readonly=True, help='Most common outcome.')
    top_hours = fields.Char(readonly=True, help='Hours of the day with the most calls.')
    top_terms = fields.Char(
        readonly=True, help='Words said in more of these calls than in calls overall.')
    member_ids = fields.One2many(
        'connect.learning.cluster.member', 'cluster_id', readonly=True, help='Calls in the cluster.')
    company_id = fields.Many2one(
        related='run_id.company_id', store=True, help='Company of the clustering.')

    def action_view_calls(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.name,
            'res_model': 'connect.call',
            'view_mode': 'list,form',
            'domain': [('learning_member_ids.cluster_id', '=', self.id)],
        }
