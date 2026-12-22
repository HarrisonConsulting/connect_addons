
# -*- encoding: utf-8 -*-
{
    'name': 'Connect Enqueue module',
    'version': '1.12.17',
    'author': 'Oduist, Harrison Consulting, LLC',
    'price': 0,
    'currency': 'EUR',
    'maintainer': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Connect Enqueue module',
    'description': "",
    'depends': ['connect', 'connect_twilio', 'connect_pbx', 'connect_callout', 'queue_job', 'calendar'],
    'data': [
        # Security (groups + access first)
        'security/admin.xml',
        'security/user.xml',
        'security/webhook.xml',
        # supervisor_group must precede ir.model.access.csv rows that
        # reference connect_enqueue.group_connect_supervisor.
        'data/supervisor_group.xml',
        'security/ir.model.access.csv',
        'security/agent_record_rules.xml',
        # team_default must load AFTER security CSV (access rows must
        # exist) and BEFORE any data that references team_unassigned.
        'data/team_default.xml',
        # Data
        'data/queue_job_channel_data.xml',
        'data/cron.xml',
        'data/audio_defaults.xml',
        'data/activity_defaults.xml',
        'data/acw_reason_defaults.xml',
        'data/not_ready_reasons.xml',
        'data/ir_cron.xml',
        # Workflow rule engine
        'data/default_workflows.xml',
        'data/ir_cron_phase3.xml',
        # EWT/SL audio + crons
        'data/queue_audio_phase4.xml',
        'data/ir_cron_phase4.xml',
        # Per-channel audio templates + per-channel SL targets
        'data/channel_audio.xml',
        'data/sl_target_phase5.xml',
        'data/ir_cron_phase5.xml',
        # Operator-managed caller prompts (greeting/position/
        # callback confirmations + global system prompts). Must load before
        # the queue views that surface the *_audio_id fields.
        'data/audio_phase6.xml',
        # Views
        'views/queue.xml',
        'views/call.xml',
        'views/attempt.xml',
        'views/number.xml',
        # agent.xml defines agent_menu_root; all views that reference it
        # (team, agent_queue, skill, agent_skill, agent_channel_capacity)
        # must load after.
        'views/agent.xml',
        'views/agent_queue.xml',
        'views/skill.xml',
        'views/agent_skill.xml',
        'views/agent_channel_capacity.xml',
        'views/team.xml',
        'views/task.xml',
        'views/task_reservation.xml',
        'views/health.xml',
        # workflow + rule + simulation views; task_phase3 extends task
        # views and must load after task.xml.
        'views/workflow.xml',
        'views/workflow_rule.xml',
        'views/workflow_simulation.xml',
        'views/task_phase3.xml',
        # queue_phase4 and task_phase4 inherit core views and must
        # load after them.
        'views/sl_target.xml',
        'views/sl_alert.xml',
        'views/sl_attainment_pivot.xml',
        'views/schedule.xml',
        'views/supervisor_audit.xml',
        'views/queue_phase4.xml',
        'views/task_phase4.xml',
        # Channel handlers, conversation sessions, work bindings
        'views/conversation_session.xml',
        'views/work_binding.xml',
        'views/queue_phase5.xml',
        'views/task_phase5.xml',
    ],
    'demo': [],
    'installable': True,
    'application': False,
    'auto_install': False,
    'images': ['static/description/logo.png'],
    'assets': {
        'web.assets_backend': [
            # Subscribes to bus channel `connect_enqueue.queue_dashboard`
            # and reloads the kanban on `queue_dashboard_changed`.
            'connect_enqueue/static/src/js/queue_dashboard_kanban.js',
            # Backend-only: the activity catalog screen renders each status's
            # glyph beside the class name that produces it.
            'connect_enqueue/static/src/fields/icon_field.js',
            'connect_enqueue/static/src/fields/icon_field.xml',
            'connect_enqueue/static/src/fields/icon_field.scss',
            # Bundle-agnostic agent components. They live under core/common so
            # the same source compiles into both web.assets_backend (here) and
            # web.assets_frontend (connect_portal) — authored once, mounted in
            # the backend softphone and on the portal console alike.
            'connect_enqueue/static/src/core/common/activity/agent_activity_service.js',
            'connect_enqueue/static/src/core/common/activity/activity.js',
            'connect_enqueue/static/src/core/common/activity/activity.xml',
            'connect_enqueue/static/src/core/common/activity/activity.scss',
            'connect_enqueue/static/src/core/common/work_console/work_console.js',
            'connect_enqueue/static/src/core/common/work_console/work_console.xml',
            'connect_enqueue/static/src/core/common/work_console/work_console.scss',
            # Backend-only Phone patch: wires the components into the softphone
            # systray. Loaded after the components so the imports resolve.
            'connect_enqueue/static/src/components/phone/phone/phone.js',
            'connect_enqueue/static/src/components/phone/phone/phone.xml',
            'connect_enqueue/static/src/components/phone/tray/tray.js',
        ],
        'web.assets_tests': [
            'connect_enqueue/static/tests/tours/activity_toggle.js',
            'connect_enqueue/static/tests/tours/workflow_simulation_tour.js',
            'connect_enqueue/static/tests/tours/supervisor_monitor_tour.js',
            'connect_enqueue/static/tests/tours/sl_dashboard_tour.js',
            'connect_enqueue/static/tests/tours/chat_offer_tour.js',
            'connect_enqueue/static/tests/tours/email_offer_tour.js',
            'connect_enqueue/static/tests/tours/work_tab_row_tour.js',
        ],
    },
    'post_init_hook': 'post_init_hook',
    'uninstall_hook': 'uninstall_hook',
}
