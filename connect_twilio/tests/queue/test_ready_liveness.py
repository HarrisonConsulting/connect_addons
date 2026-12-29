# -*- coding: utf-8 -*-
"""A-07 — Ready-liveness: a dead endpoint stops being an ACD candidate.

'Ready' has no timeout and the stuck-activity reconciler sweeps only
busy/transitory categories, so an agent whose browser session died while
Ready stayed "Ready" indefinitely (production: agents Ready continuously
for 7 weeks; a SIP bridge pseudo-agent permanently Ready as the sole
candidate on a queue), absorbing offers and full ring-outs nothing could
ever answer.

`_reconcile_stale_ready` flips an assignable agent Offline when none of
the three read-only liveness signals — mail.presence.last_poll (core
websocket heartbeat), connect_user.presence_updated (softphone events),
activity_changed_at (the transition itself) — is fresher than the
per-agent `ready_liveness_timeout_seconds` (default 900, 0 disables).
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestReadyLiveness(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True,
        ).create({
            'friendly_name': 'Liveness Domain', 'subdomain': 'liveness',
        })
        cls.Agent = cls.env['connect.agent']
        cls.ready = cls.env.ref('connect.activity_ready')
        cls.offline = cls.env.ref('connect.activity_offline')
        # A guaranteed non-assignable activity. Deliberately NOT the seeded
        # Lunch record: activity_defaults.xml is noupdate and prod-shaped
        # databases carry human-edited categories (on the 038-stripe clone
        # Lunch is category 'available'), so seed records prove nothing.
        cls.unavailable = cls.env['connect.agent.activity'].create({
            'name': 'A07 Away', 'category': 'unavailable',
        })

    def _agent(self, username, odoo_user=None, timeout=900):
        user = self.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'username': username, 'domain': self.domain.id,
                'sip_enabled': True, 'client_enabled': False,
                'user': (odoo_user or new_test_user(self.env, login='agent_' + username)).id,
            })
        agent = self.Agent.create({
            'connect_user_id': user.id,
            'ready_liveness_timeout_seconds': timeout,
        })
        agent.set_activity(self.ready.id)
        return agent

    def _backdate_transition(self, agent, seconds):
        """Age the current activity log so activity_changed_at (related
        stored on current_log_id.started_at) falls outside the window."""
        agent.current_log_id.write({
            'started_at': fields.Datetime.now() - timedelta(seconds=seconds),
        })

    # ------------------------------------------------------------------
    # The flip
    # ------------------------------------------------------------------
    def test_stale_ready_flips_offline(self):
        """No websocket presence, no softphone heartbeat, transition old:
        the production 3CX shape. The sweep transitions the agent
        Offline so can_be_assigned — the dispatcher's single eligibility
        truth — excludes it."""
        agent = self._agent('stalea07')
        self._backdate_transition(agent, 1000)
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.offline)
        self.assertFalse(agent.activity_id.can_be_assigned)
        self.assertEqual(agent.current_log_id.source, 'reconciler')

    def test_cron_runs_the_sweep(self):
        """End-to-end: the every-minute reconciler cron covers Ready now."""
        agent = self._agent('stalecrona07')
        self._backdate_transition(agent, 1000)
        self.Agent._cron_reconcile_stuck_activities()
        self.assertEqual(agent.activity_id, self.offline)

    def test_flip_revokes_open_offer(self):
        """A stale agent flipped mid-offer has the reservation revoked (via
        _apply_transition's non-busy/transitory branch) so the task is
        re-dispatched instead of ringing a dead endpoint to timeout."""
        queue = self.env['connect.queue'].create({
            'name': 'Liveness Q', 'strategy': 'ring_all',
        })
        agent = self._agent('staleoffera07')
        self._backdate_transition(agent, 1000)
        now = fields.Datetime.now()
        with patch.object(type(self.env['connect.dispatcher']),
                          'dispatch_task', return_value=False):
            task = self.env['connect.task'].sudo().create({
                'queue_id': queue.id,
                'caller_sid': 'CArl_offer',
                'state': 'pending',
            })
            res = self.env['connect.task.reservation'].sudo().create({
                'task_id': task.id, 'agent_id': agent.id,
                'state': 'offered',
                'offered_at': now - timedelta(seconds=20),
                'timeout_at': now + timedelta(seconds=10),
            })
            self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.offline)
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'revoked')

    # ------------------------------------------------------------------
    # Each liveness signal keeps the agent Ready on its own
    # ------------------------------------------------------------------
    def test_fresh_transition_is_grace(self):
        """An agent who JUST went Ready is live by definition — the
        transition stamp gives a full threshold window even with no
        presence signal at all (e.g. set Ready from the backend)."""
        agent = self._agent('freshtxa07')
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.ready)

    def test_softphone_heartbeat_keeps_ready(self):
        """connect_user.presence_updated (phone.js Device events) alone is
        proof of life, without any Odoo websocket row."""
        agent = self._agent('softphonea07')
        self._backdate_transition(agent, 1000)
        agent.connect_user_id.sudo().write({
            'presence_updated': fields.Datetime.now(),
        })
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.ready)

    def test_websocket_presence_keeps_ready(self):
        """mail.presence.last_poll for the agent's Odoo user alone is proof
        of life — the agent works the backend even if the softphone JS
        never fires an event."""
        odoo_user = self.env['res.users'].create({
            'name': 'Live Agent A07', 'login': 'live_agent_a07',
        })
        agent = self._agent('websocketa07', odoo_user=odoo_user)
        self._backdate_transition(agent, 1000)
        self.env['mail.presence'].sudo().create({'user_id': odoo_user.id})
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.ready)

    def test_stale_websocket_presence_does_not_save(self):
        """An old mail.presence row (tab long gone) is not liveness."""
        odoo_user = self.env['res.users'].create({
            'name': 'Gone Agent A07', 'login': 'gone_agent_a07',
        })
        agent = self._agent('gonewsa07', odoo_user=odoo_user)
        self._backdate_transition(agent, 1000)
        self.env['mail.presence'].sudo().create({
            'user_id': odoo_user.id,
            'last_poll': fields.Datetime.now() - timedelta(seconds=2000),
        })
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.offline)

    # ------------------------------------------------------------------
    # Scope and the 0-disables escape hatch
    # ------------------------------------------------------------------
    def test_zero_disables(self):
        """timeout=0 exempts a vouched-for headless endpoint; it is then
        policed only by offer outcomes (cooldown / auto-Not-Ready)."""
        agent = self._agent('exempta07', timeout=0)
        self._backdate_transition(agent, 100000)
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.ready)

    def test_non_assignable_states_untouched(self):
        """Only can_be_assigned states matter: a stale agent in an
        unavailable state keeps it — they receive no offers, so there is
        nothing to protect and nothing honest about flipping them."""
        agent = self._agent('awaya07')
        agent.set_activity(self.unavailable.id)
        self._backdate_transition(agent, 100000)
        self.Agent._reconcile_stale_ready()
        self.assertEqual(agent.activity_id, self.unavailable)
