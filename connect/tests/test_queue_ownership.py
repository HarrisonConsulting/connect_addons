# -*- coding: utf-8 -*-
"""Core owns the queue and campaign engines; the retired modules own nothing."""

from odoo.tests import TransactionCase, tagged

QUEUE_MODELS = (
    'connect.queue', 'connect.task', 'connect.task.reservation', 'connect.agent',
    'connect.dispatcher', 'connect.queue.attempt', 'connect.team', 'connect.sl.target',
    'connect.callout', 'connect.callout_contact', 'connect.callout_choice', 'connect.callout_log',
)
RETIRED = ('connect_enqueue', 'connect_callout')


@tagged('post_install', '-at_install')
class TestQueueOwnership(TransactionCase):

    def test_core_declares_the_engines(self):
        for model in QUEUE_MODELS:
            ir_model = self.env['ir.model']._get(model)
            self.assertIn('connect', ir_model.modules.split(', '), model)

    def test_retired_modules_hold_no_records(self):
        self.assertFalse(self.env['ir.model.data'].search_count([('module', 'in', RETIRED)]))

    def test_retired_modules_stay_only_for_a_dependent(self):
        """A retired module is uninstalled unless an installed module still depends on it."""
        Module = self.env['ir.module.module']
        for module in Module.search([('name', 'in', RETIRED), ('state', '!=', 'uninstalled')]):
            dependents = Module.search([
                ('name', 'not in', RETIRED),
                ('state', '=', 'installed'),
                ('dependencies_id.name', '=', module.name),
            ])
            self.assertTrue(dependents, '%s is installed with nothing depending on it' % module.name)

    def test_queue_jobs_run_on_the_connect_channel(self):
        if 'queue.job.channel' not in self.env:
            self.skipTest('queue_job is not installed')
        self.assertFalse(self.env['queue.job.channel'].search(
            [('name', 'in', ('twilio_queue', 'twilio_queue_retry'))]))
        for channel in self.env['queue.job.channel'].search(
                [('name', 'in', ('connect_queue', 'connect_queue_retry'))]):
            self.assertEqual(channel.complete_name, 'root.' + channel.name)
