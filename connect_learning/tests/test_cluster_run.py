# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.queue_job.tests.common import trap_jobs

from .common import LearningCase


@tagged('post_install', '-at_install')
class TestClusterRun(LearningCase, TransactionCase):

    def setUp(self):
        super().setUp()
        # A digit group short enough to be stored as it is.
        self.number = '8361'
        short = [{'direction': 'incoming', 'status': 'no-answer', 'duration': 5,
                  'transcript': 'refund invoice %s' % self.number}] * 12
        long = [{'direction': 'outgoing', 'status': 'completed', 'duration': 900,
                 'transcript': 'delivery parcel courier'}] * 8
        self.calls = self.env['connect.call'].create([dict(values) for values in short + long])
        self.last = self.calls[0]

    def cluster(self, **values):
        run = self.env['connect.learning.cluster.run'].create(dict(
            {'k_max': 4, 'date_from': self.last.create_date}, **values))
        with trap_jobs() as trap:
            run.action_run()
        job = trap.enqueued_jobs[0]
        self.assertFalse(job.args)
        self.assertFalse(job.kwargs)
        run._run_job()
        return run

    def members(self, run):
        return run.cluster_ids.member_ids.filtered(lambda member: member.call_id in self.calls)

    def test_members_cover_the_scope_and_repeat(self):
        first = self.cluster()
        self.assertEqual(first.state, 'done', first.error_type)
        self.assertEqual(first.call_count, len(first._calls()))
        self.assertEqual(sum(first.cluster_ids.mapped('size')), first.call_count)
        self.assertEqual(self.members(first).call_id, self.calls)
        self.assertEqual(first.model_id.kind, 'kmeans')
        self.assertTrue(first.model_id.weights)
        self.assertGreaterEqual(first.k, 2)
        second = self.cluster()
        self.assertEqual(
            sorted(sorted(c.member_ids.call_id.ids) for c in first.cluster_ids),
            sorted(sorted(c.member_ids.call_id.ids) for c in second.cluster_ids))
        self.assertTrue(second.is_latest)
        self.assertFalse(first.is_latest)

    def test_clusters_name_no_numbers_and_drill_down(self):
        run = self.cluster()
        words = ' '.join(run.cluster_ids.mapped('top_terms') + run.cluster_ids.mapped('name'))
        self.assertIn('refund', words)
        self.assertIn(self.number, self.calls[0].transcript)
        self.assertNotRegex(' '.join(run.cluster_ids.mapped('top_terms')), r'\d')
        cluster = run.cluster_ids[0]
        action = cluster.action_view_calls()
        self.assertEqual(
            self.env['connect.call'].search(action['domain']), cluster.member_ids.call_id)

    def test_metrics_pivots_read(self):
        run = self.cluster()
        member = self.env['connect.learning.cluster.member']
        rows = member._read_group(
            [('run_id', '=', run.id)], ['hour', 'weekday', 'outcome', 'direction'],
            ['__count', 'duration:avg', 'wait_seconds:avg'])
        self.assertEqual(sum(row[4] for row in rows), run.call_count)

    def test_too_few_calls_fail_the_run(self):
        run = self.cluster(date_to='2000-01-01 00:00:00')
        self.assertEqual((run.state, run.error_type), ('failed', 'UserError'))

    def test_the_monthly_run_queues_one(self):
        Run = self.env['connect.learning.cluster.run']
        before = Run.search([])
        with trap_jobs() as trap:
            Run._cron_cluster()
        self.assertEqual(len(Run.search([]) - before), 1)
        trap.assert_jobs_count(1)

    def test_clusters_are_for_managers_and_are_never_put_in_use(self):
        run = self.cluster()
        reviewer = self.user_with('cluster-reviewer', 'connect_learning.group_learning_reviewer')
        with self.assertRaises(AccessError):
            run.cluster_ids.with_user(reviewer).read(['name'])
        with self.assertRaises(UserError):
            run.model_id.action_train()
        with self.assertRaises(UserError):
            run.model_id.action_promote()
