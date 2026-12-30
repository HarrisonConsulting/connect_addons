# -*- coding: utf-8 -*-
"""Standard inbound voice caller-into-conference tests (Design B).

These cover the fix for the dead-air bug: the standard inbound caller is
placed into the SAME per-task Twilio conference the dispatcher dials each
agent into — replacing the legacy split where the caller sat in an
``<Enqueue>`` Twilio Queue while the agent answered into an empty conference.

Covered:
  - queue.render() emits a per-task ``<Conference>`` join (NOT ``<Enqueue>``)
    and creates the task with conference_name set BEFORE any agent dial.
  - the conference waitUrl loop returns only conference-legal verbs.
  - the agent leg reuses the pre-set conference_name (no fresh room).
  - abandon-while-holding marks the task abandoned (the old <Enqueue>
    QueueResult=hangup responsibility, re-expressed against the conference).
"""

from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCallerConference(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A queue with NO enabled agents: connect.task.create fires the
        # dispatcher synchronously, and with zero candidates dispatch is a
        # no-op (no Twilio dial), keeping render() hermetic for the test.
        cls.queue = cls.env['connect.queue'].create({
            'name': 'CC Q', 'task_channel': 'voice',
        })
        cls.Task = cls.env['connect.task'].sudo()
        # A real agent + connect.user so the conference-name-reuse assertion
        # ALWAYS runs (it used to search()+skipTest, so on a fresh/clone DB
        # the single most load-bearing assertion silently never executed).
        # The agent is deliberately NOT enrolled in cls.queue, so render()
        # stays hermetic (cls.queue still has zero candidate agents).
        cls.domain = cls.env['connect.twilio.domain'].with_context(
            no_twilio_create=True).create({
                'friendly_name': 'CC Domain',
                'subdomain': 'ccq',
            })
        cls.agent = cls._make_agent('ccagent')

    @classmethod
    def _make_agent(cls, username):
        odoo_user = cls.env['res.users'].create({
            'name': username, 'login': f'{username}@example.com'})
        user = cls.env['connect.user'].with_context(
            no_twilio_create=True).create({
                'user': odoo_user.id,
                'username': username,
                'domain': cls.domain.id,
                'sip_enabled': False,
                'client_enabled': True,
            })
        return cls.env['connect.agent'].create({'connect_user_id': user.id})

    # ------------------------------------------------------------------
    # render(): caller joins the per-task conference (NOT <Enqueue>)
    # ------------------------------------------------------------------
    def test_render_places_caller_in_conference(self):
        request = {'CallSid': 'CA_cc_render', 'From': '+15551112222'}
        twiml = self.queue.render(request)

        # The whole point: a conference join, never an <Enqueue> Twilio Queue.
        self.assertIn('<Conference', twiml)
        self.assertNotIn('<Enqueue', twiml)

        task = self.Task.search([('caller_sid', '=', 'CA_cc_render')], limit=1)
        self.assertTrue(task, 'render() must create the connect.task')
        # conference_name established at caller-entry, before any agent dial.
        self.assertTrue(task.conference_name)
        self.assertTrue(task.conference_name.endswith(f'-{task.id}'))
        self.assertIn(task.conference_name, twiml)

        # Caller-leg conference flags + lifecycle wiring.
        self.assertIn('startConferenceOnEnter="false"', twiml)
        self.assertIn('endConferenceOnExit="true"', twiml)
        self.assertIn('task_conference_status', twiml)   # statusCallback
        self.assertIn('render_wait_app', twiml)          # waitUrl

    def test_render_idempotent_on_caller_sid(self):
        request = {'CallSid': 'CA_cc_idem', 'From': '+15551110000'}
        self.queue.render(request)
        self.queue.render(request)
        tasks = self.Task.search([('caller_sid', '=', 'CA_cc_idem')])
        self.assertEqual(len(tasks), 1,
                         'a re-fired inbound webhook must not double-create')

    # ------------------------------------------------------------------
    # waitUrl loop: conference-legal verbs only
    # ------------------------------------------------------------------
    def test_wait_loop_is_conference_legal(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', 'https://hold.example/music.mp3')
        request = {'CallSid': 'CA_cc_wait', 'From': '+15551113333'}
        self.queue.render(request)
        wait = self.queue.render_wait_app(self.queue.id, request)
        # Hold music + re-poll loop, no Gather/Enqueue (illegal/irrelevant in
        # a conference waitUrl).
        self.assertIn('<Play', wait)
        self.assertIn('<Redirect', wait)
        self.assertNotIn('<Gather', wait)
        self.assertNotIn('<Enqueue', wait)

    def test_wait_loop_without_music_plays_twilio_hold_music(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'connect.default_hold_music_url', '')
        request = {'CallSid': 'CA_cc_default_music', 'From': '+15551113334'}
        self.queue.render(request)
        wait = self.queue.render_wait_app(self.queue.id, request)
        self.assertIn('<Play>https://com.twilio.music.classical.s3.amazonaws.com'
                      '/BusyStrings.mp3</Play>', wait)
        self.assertNotIn('<Pause', wait)

    def test_wait_app_plays_inline_and_every_poll_asks_the_queue(self):
        self.env['connect.settings'].sudo().set_param('api_url', 'https://calls.example.org/')
        app = self.env['connect.twilio.twiml'].sudo().with_context(
            twilio_local_draft=True).create({
                'name': 'CC Wait App',
                'twiml': '<?xml version="1.0" encoding="UTF-8"?><Response>'
                         '<Say>Please keep holding.</Say><Redirect/></Response>',
            })
        self.queue.wait_app = app
        request = {'CallSid': 'CA_cc_wait_app', 'From': '+15551113335'}
        self.queue.render(request)
        Queue = type(self.env['connect.queue'])
        with patch.object(Queue, '_hold_decision', autospec=True,
                          return_value='hold') as decide:
            first = self.queue.render_wait_app(self.queue.id, request)
            second = self.queue.render_wait_app(self.queue.id, request)
        self.assertEqual(decide.call_count, 2)
        for wait in (first, second):
            self.assertIn('<Say>Please keep holding.</Say>', wait)
            # A bare Redirect re-requests this waitUrl document.
            self.assertRegex(wait, r'<Redirect\s*/>')
            self.assertNotIn(app.voice_url or 'twiml/', wait)

    # ------------------------------------------------------------------
    # conference_name: established once, reused by the agent leg
    # ------------------------------------------------------------------
    def test_ensure_conference_name_idempotent(self):
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_name'})
        name = task._ensure_conference_name()
        self.assertTrue(name.startswith('task-'))
        self.assertTrue(name.endswith(f'-{task.id}'))
        # Re-entry returns the same name; never mints a new room.
        self.assertEqual(task._ensure_conference_name(), name)
        # A preset name is preserved verbatim.
        task.conference_name = 'task-preset-9'
        self.assertEqual(task._ensure_conference_name(), 'task-preset-9')

    def test_dial_agent_standard_reuses_conference_name(self):
        agent = self.agent
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_reuse',
            'caller_number': '+15551114444',
            'conference_name': 'task-preset-reuse',
        })
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id, 'agent_id': agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client') as gc:
            gc.return_value.calls.create.return_value.sid = 'CA_agent_leg'
            self.env['connect.dispatcher']._dial_agent_standard(res)
            # The agent leg must dial INTO the pre-set room, not a new one.
            self.assertTrue(gc.return_value.calls.create.called)
            twiml = gc.return_value.calls.create.call_args.kwargs['twiml']
        self.assertIn('task-preset-reuse', twiml)
        self.assertIn('startConferenceOnEnter="true"', twiml)
        task.invalidate_recordset(['conference_name'])
        self.assertEqual(task.conference_name, 'task-preset-reuse')

    def test_dial_agent_without_caller_number_uses_default_callerid(self):
        """A task with no caller number dials the agent from the default outgoing caller id."""
        self.env['connect.twilio.outgoing_callerid'].create({
            'friendly_name': 'CC Default',
            'number': '+15551119999',
            'callerid_type': 'number',
            'is_default': True,
        })
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_nocaller',
            'conference_name': 'task-preset-nocaller',
        })
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id, 'agent_id': self.agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
        })
        with patch.object(
                self.env['connect.settings'].__class__, 'get_client') as gc:
            gc.return_value.calls.create.return_value.sid = 'CA_agent_nocaller'
            self.assertTrue(self.env['connect.dispatcher']._dial_agent_standard(res))
            from_ = gc.return_value.calls.create.call_args.kwargs['from_']
        self.assertEqual(from_, '+15551119999')

    # ------------------------------------------------------------------
    # Abandon-while-holding
    # ------------------------------------------------------------------
    def test_abandon_while_holding(self):
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_aband'})
        self.assertEqual(task.state, 'pending')
        self.assertTrue(task._abandon_while_holding('test'))
        self.assertEqual(task.state, 'abandoned')
        self.assertTrue(task.abandoned_at)
        self.assertTrue(task.ended_at)
        # Idempotent: a second leave event must not re-abandon.
        self.assertFalse(task._abandon_while_holding('test'))

    def test_abandon_double_fire_idempotent(self):
        """TASK A: on call-end TWO abandon signals fire as separate requests
        (conference participant-leave AND the caller-leg terminal callstatus
        backup). Both UPDATE the same task + reservation rows. The
        transaction-scoped advisory lock at the top of _abandon_while_holding
        serializes them; the second sees state='abandoned' and no-ops. Here we
        fire it twice in sequence (the post-lock re-read makes the guard
        correct) and assert a SINGLE abandon with an open reservation revoked
        exactly once."""
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_double'})
        res = self.env['connect.task.reservation'].sudo().create({
            'task_id': task.id, 'agent_id': self.agent.id,
            'offered_at': fields.Datetime.now(),
            'timeout_at': fields.Datetime.now(),
            'state': 'offered',
        })
        # First signal wins.
        self.assertTrue(task._abandon_while_holding('caller_left_conference'))
        self.assertEqual(task.state, 'abandoned')
        first_abandoned_at = task.abandoned_at
        res.invalidate_recordset(['state', 'outcome'])
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'revoked')
        # Second concurrent signal: no-ops (no 500, no re-abandon, no
        # re-revoke / re-dispatch).
        self.assertFalse(task._abandon_while_holding('caller_leg_terminal'))
        task.invalidate_recordset(['state', 'abandoned_at'])
        self.assertEqual(task.state, 'abandoned')
        self.assertEqual(task.abandoned_at, first_abandoned_at,
                         'second fire must not rewrite abandoned_at')
        res.invalidate_recordset(['state', 'outcome'])
        self.assertEqual(res.state, 'closed')
        self.assertEqual(res.outcome, 'revoked')

    def test_abandon_skips_non_holding(self):
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_assigned'})
        task.write({'state': 'assigned'})
        self.assertFalse(task._abandon_while_holding('test'))
        self.assertEqual(task.state, 'assigned')

    def test_conference_exit_abandons_caller(self):
        """A caller participant-leave on a holding task → abandoned."""
        request = {'CallSid': 'CA_cc_exit', 'From': '+15551115555'}
        self.queue.render(request)
        task = self.Task.search([('caller_sid', '=', 'CA_cc_exit')], limit=1)
        # caller leg (no connect.channel with is_queue_agent_dial) leaving.
        task._on_caller_exit('twilio', 'CA_cc_exit', False)
        self.assertEqual(task.state, 'abandoned')

    def test_conference_exit_ignores_agent_leg(self):
        """An agent leg leaving (ring_all loser kick / normal end) is NOT an
        abandon."""
        request = {'CallSid': 'CA_cc_agentleave', 'From': '+15551116666'}
        self.queue.render(request)
        task = self.Task.search(
            [('caller_sid', '=', 'CA_cc_agentleave')], limit=1)
        # An agent-dial channel for some other sid.
        self.env['connect.channel'].sudo().create({
            'sid': 'CA_agent_x', 'is_queue_agent_dial': True,
            'queue_entry_id': task.id,
        })
        task._on_caller_exit('twilio', 'CA_agent_x', False)
        self.assertEqual(task.state, 'pending',
                         'agent leg leaving must not abandon the task')

    # ------------------------------------------------------------------
    # FIX 1 — a requested callback must NOT be abandoned on caller hangup
    # ------------------------------------------------------------------
    def test_callback_requested_blocks_abandon(self):
        """A pending task with callback_requested=True must survive the
        caller-leg hangup → conference-leave → _abandon_while_holding path:
        the callback was a deliberate exit, not an abandonment."""
        task = self.Task.create({
            'queue_id': self.queue.id, 'caller_sid': 'CA_cc_cbreq',
            'callback_requested': True,
        })
        self.assertEqual(task.state, 'pending')
        self.assertFalse(
            task._abandon_while_holding('caller_left_conference'),
            'callback_requested must short-circuit the abandon')
        self.assertEqual(task.state, 'pending')
        # Sanity: without the flag the same task DOES abandon.
        task.write({'callback_requested': False})
        self.assertTrue(task._abandon_while_holding('caller_left_conference'))
        self.assertEqual(task.state, 'abandoned')

    # ------------------------------------------------------------------
    # caller_redirected_at guard — deliberate REST redirect vs. real hangup
    # ------------------------------------------------------------------
    def test_redirect_guard_keeps_pending_when_leg_alive(self):
        """A fresh caller_redirected_at stamp + a still-alive caller leg
        (overflow / callback-offer IVR redirect) must NOT abandon."""
        request = {'CallSid': 'CA_cc_redir', 'From': '+15551117777'}
        self.queue.render(request)
        task = self.Task.search([('caller_sid', '=', 'CA_cc_redir')], limit=1)
        task.write({'caller_redirected_at': fields.Datetime.now()})
        with patch.object(type(task), '_caller_leg_ended',
                          return_value=False):
            task._on_caller_exit('twilio', 'CA_cc_redir', False)
        self.assertEqual(
            task.state, 'pending',
            'a deliberate redirect with a live caller leg must not abandon')

    def test_redirect_guard_abandons_when_leg_terminal(self):
        """Same redirect stamp, but the caller leg is genuinely terminal
        (real hangup) → DOES abandon."""
        request = {'CallSid': 'CA_cc_redir2', 'From': '+15551118888'}
        self.queue.render(request)
        task = self.Task.search([('caller_sid', '=', 'CA_cc_redir2')], limit=1)
        task.write({'caller_redirected_at': fields.Datetime.now()})
        with patch.object(type(task), '_caller_leg_ended',
                          return_value=True):
            task._on_caller_exit('twilio', 'CA_cc_redir2', False)
        self.assertEqual(
            task.state, 'abandoned',
            'a terminal caller leg is a real hangup → abandon')

    # ------------------------------------------------------------------
    # FIX 2 — the callback offer is one-shot (clears callback_offer_eligible)
    # ------------------------------------------------------------------
    def test_callback_offer_is_one_shot(self):
        """The offer branch must clear callback_offer_eligible BEFORE pushing
        the offer, so a waitUrl re-poll does not extract the caller again."""
        offer_audio = self.env['connect.audio'].create({
            'name': 'CC Offer', 'source': 'twilio_tts',
            'static_text': 'Press 1 for a callback.',
        })
        queue = self.env['connect.queue'].create({
            'name': 'CC Offer Q', 'task_channel': 'voice',
            'callback_offer_audio_id': offer_audio.id,
        })
        task = self.env['connect.task'].sudo().create({
            'queue_id': queue.id, 'caller_sid': 'CA_cc_offer',
            'callback_offer_eligible': True,
        })
        request = {'CallSid': 'CA_cc_offer', 'From': '+15551119999'}
        QueueCls = type(queue)
        with patch.object(QueueCls, '_push_twiml_to_call') as push:
            queue.on_hold('twilio', task, request)
            # The guard flag flipped, so the offer fired exactly once.
            task.invalidate_recordset(['callback_offer_eligible'])
            self.assertFalse(
                task.callback_offer_eligible,
                'offer branch must clear callback_offer_eligible')
            self.assertEqual(push.call_count, 1)
            # A second re-poll must NOT re-push the offer.
            queue.on_hold('twilio', task, request)
            self.assertEqual(
                push.call_count, 1,
                'offer must be one-shot — no second extraction on re-poll')

    def test_render_under_webhook_user_no_accesserror(self):
        """render() runs as the restricted connect.user_connect_webhook user
        (the inbound number webhook's user), which cannot read
        connect.queue.required.skill or write connect.task. render() must
        sudo internally. Regression for the live "A system error occurred"
        AccessError: the admin-context tests all passed while the real
        webhook raised, because TransactionCase runs as admin.
        """
        webhook_user = self.env.ref('connect.user_connect_webhook')
        request = {'CallSid': 'CA_webhook_acl', 'From': '+15550000001'}
        twiml = self.queue.with_user(webhook_user).render(request)
        self.assertIn(
            '<Conference', twiml,
            'webhook-user render must produce conference TwiML, not error')
