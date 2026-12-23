# -*- coding: utf-8 -*-
"""A clustering of calls: what is read, what was found."""
import base64
import logging
from collections import Counter
from datetime import timedelta

import numpy as np

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..learning import call_features, kmeans, store, topics
from .learning_run import CHANNEL

_logger = logging.getLogger(__name__)

# The topic columns together weigh as much as this many ordinary columns.
TOPIC_WEIGHT = 4.0
MIN_CALLS = 10


class ClusterRun(models.Model):
    _name = 'connect.learning.cluster.run'
    _description = 'Connect call clustering'
    _order = 'id desc'

    name = fields.Char(
        required=True, default=lambda self: _('Call clusters'), help='Label of this clustering.')
    source = fields.Selection(
        [('call', 'All calls'), ('voicemail', 'Voicemails')], default='call', required=True,
        help='Which calls are grouped.')
    date_from = fields.Datetime(help='Only calls created from this time.')
    date_to = fields.Datetime(help='Only calls created up to this time.')
    k_max = fields.Integer(
        string='Most clusters', default=12, help='Largest number of clusters that is tried.')
    seed = fields.Integer(default=1, help='Random seed. The same seed and calls give the same clusters.')
    state = fields.Selection(
        [('draft', 'Draft'), ('queued', 'Queued'), ('running', 'Running'), ('done', 'Done'),
         ('failed', 'Failed')], default='draft', required=True, readonly=True, help='Where the run is.')
    is_latest = fields.Boolean(
        readonly=True, copy=False, help='The newest finished clustering of these calls.')
    feature_version = fields.Char(readonly=True, help='How calls were turned into numbers.')
    feature_names = fields.Json(readonly=True, help='The columns the calls were compared on.')
    k = fields.Integer('Clusters', readonly=True, help='Number of clusters chosen.')
    silhouette = fields.Float(
        readonly=True, digits=(4, 3),
        help='How well separated the clusters are, from -1 to 1. Higher is clearer.')
    silhouette_by_k = fields.Json(readonly=True, help='Separation score for each number of clusters tried.')
    call_count = fields.Integer('Calls', readonly=True, help='Calls grouped.')
    queue_collected = fields.Boolean(
        readonly=True, help='Whether any of these calls went through a queue.')
    model_id = fields.Many2one(
        'connect.learning.model', readonly=True, help='Stored centres of the clusters.')
    cluster_ids = fields.One2many(
        'connect.learning.cluster', 'run_id', readonly=True, help='Clusters found.')
    started_at = fields.Datetime(readonly=True, help='When the run started.')
    finished_at = fields.Datetime(readonly=True, help='When the run ended.')
    error_type = fields.Char(
        readonly=True, help='Kind of failure. Messages are not kept, they may quote text.')
    company_id = fields.Many2one(
        'res.company', default=lambda self: self.env.company, required=True,
        help='Company of the run.')

    def action_run(self):
        self.env['connect.learning.model']._check_manager()
        for run in self:
            if run.state not in ('draft', 'failed'):
                raise UserError(_('This clustering has already been started.'))
            run.sudo().write({'state': 'queued', 'error_type': False})
            run.sudo().with_delay(
                channel=CHANNEL, description=_('Call clustering %s', run.id))._run_job()
        return True

    def action_view_queue(self):
        self.ensure_one()
        action = self.env['ir.actions.actions']._for_xml_id(
            'connect_learning.action_learning_metrics_queue')
        action['domain'] = [('run_id', '=', self.id), ('queued', '=', True)]
        return action

    @api.model
    def _cron_cluster(self, days=90):
        """Group the calls of the last ``days``."""
        since = fields.Datetime.now() - timedelta(days=days)
        if self.env['connect.call'].sudo().search_count([('create_date', '>=', since)]) < MIN_CALLS:
            return
        self.create({'date_from': since}).action_run()

    def _run_job(self):
        self.ensure_one()
        run = self.sudo().with_company(self.company_id)
        if run.state == 'done':
            return
        run.write({'state': 'running', 'started_at': fields.Datetime.now()})
        try:
            with self.env.cr.savepoint():
                run._cluster()
        except Exception as error:
            # The exception type only: its message may quote data.
            _logger.error('Call clustering %s failed: %s', run.id, type(error).__name__)
            run.write({'state': 'failed', 'error_type': type(error).__name__,
                       'finished_at': fields.Datetime.now()})

    def _calls(self):
        domain = []
        if self.source == 'voicemail':
            domain.append(('voicemail_url', '!=', False))
        if self.date_from:
            domain.append(('create_date', '>=', self.date_from))
        if self.date_to:
            domain.append(('create_date', '<=', self.date_to))
        return self.env['connect.call'].sudo().search(domain, order='id')

    def _cluster(self):
        calls = self._calls()
        if len(calls) < MIN_CALLS:
            raise UserError(_('At least %s calls are needed.', MIN_CALLS))
        rows = calls._learning_call_rows()
        documents = calls._learning_call_terms()
        names, matrix = call_features.build(rows)
        matrix, mean, std = call_features.standardise(matrix)
        topic = topics.embed(documents)
        if topic.shape[1]:
            topic = topic - topic.mean(axis=0)
            total = np.sqrt((topic ** 2).sum(axis=1).mean())
            topic *= np.sqrt(TOPIC_WEIGHT) / (total if total > 0 else 1)
            matrix = np.concatenate([matrix, topic], axis=1)
            names += ['topic_%s' % index for index in range(topic.shape[1])]
        k, labels, centroids, scores = kmeans.choose(matrix, self.k_max, self.seed)
        distances = np.linalg.norm(matrix - centroids[labels], axis=1)
        self.cluster_ids.unlink()
        self._store_clusters(rows, documents, labels, distances, calls)
        self.write({
            'state': 'done', 'finished_at': fields.Datetime.now(), 'k': k,
            'silhouette': scores[k], 'silhouette_by_k': {str(key): value for key, value in scores.items()},
            'call_count': len(calls), 'feature_version': call_features.FEATURE_VERSION,
            'feature_names': names, 'queue_collected': any(row.get('queued') for row in rows),
            'model_id': self._store_model(centroids, mean, std, scores[k], len(calls)).id,
        })
        self.search([
            ('source', '=', self.source), ('company_id', '=', self.company_id.id),
            ('is_latest', '=', True)]).write({'is_latest': False})
        self.is_latest = True

    def _store_model(self, centroids, mean, std, score, count):
        arrays = {'centroids': centroids, 'mean': mean, 'std': std}
        model = self.env['connect.learning.model']._create_version('kmeans')
        model.write({
            'state': 'trained', 'seed': self.seed,
            'weights': base64.b64encode(store.dump(arrays)),
            'checksum': store.checksum(arrays),
            'feature_version': call_features.FEATURE_VERSION,
            'sample_counts': {'calls': count}, 'data_scope': 'own',
            'metrics': {'silhouette': score},
        })
        return model

    def _store_clusters(self, rows, documents, labels, distances, calls):
        order = [label for label, _size in sorted(
            Counter(labels.tolist()).items(), key=lambda item: (-item[1], item[0]))]
        for number, label in enumerate(order, start=1):
            index = np.flatnonzero(labels == label)
            members = [rows[i] for i in index]
            words = topics.top_terms(documents, labels.tolist(), label)
            outcomes = Counter(row.get('result') or row.get('status') or '' for row in members)
            hours = Counter(row['hour'] for row in members)
            cluster = self.env['connect.learning.cluster'].create({
                'run_id': self.id,
                'name': ', '.join(words[:3]) or _('Cluster %s', number),
                'sequence': number,
                'size': len(index),
                'share': len(index) / len(rows),
                'median_duration': float(np.median([row['duration'] for row in members])),
                'answered_share': sum(row['answered'] for row in members) / len(index),
                'voicemail_share': sum(row['voicemail'] for row in members) / len(index),
                'top_outcome': outcomes.most_common(1)[0][0],
                'top_hours': ', '.join('%02d:00' % hour for hour, _count in hours.most_common(3)),
                'top_terms': ', '.join(words),
            })
            self.env['connect.learning.cluster.member'].create([{
                'cluster_id': cluster.id,
                'call_id': calls[i].id,
                'distance': float(distances[i]),
                'outcome': rows[i].get('result') or rows[i].get('status'),
                'hour': rows[i]['hour'],
                'weekday': str(rows[i]['weekday']),
                'answered': rows[i]['answered'],
                'voicemail': rows[i]['voicemail'],
                'voicemail_stage': rows[i].get('voicemail_stage'),
                'has_ticket': rows[i].get('has_ticket', False),
                'queued': rows[i].get('queued', False),
                'queue_name': rows[i].get('queue'),
                'wait_seconds': rows[i].get('wait', 0),
                'abandoned': rows[i].get('abandoned', False),
            } for i in index])
