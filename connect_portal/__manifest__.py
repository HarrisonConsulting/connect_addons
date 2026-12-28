# -*- coding: utf-8 -*-
{
    'name': 'Connect Portal',
    'version': '19.0.2.0.3',
    'category': 'Phone',
    'summary': 'Third-party phone support: external portal agents on the Connect queue engine',
    'description': """
Connect Portal
==============
Lets external (share=True) portal users act as Connect telephony agents —
take queue calls, handle messages, and manage voicemail — without consuming
internal Odoo seats.

This module is twofold: it establishes a reusable portal framework (a portal
controller base, an OWL portal shell, and a data-scoping mixin) and delivers
the Connect external-agent product as that framework's first consumer.

Included: the ``group_connect_portal_agent`` security boundary (group, ACLs,
self-scoped record rules) and ``res.users`` access gate; backend provisioning
wizard; the voicemail portal (list, detail, play, transcript, stage, assign,
email-to-voicemail); the agent console (presence, work items) reusing the
queue engine's agent components; and an in-portal softphone for answering
queue calls.
    """,
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['connect', 'connect_pbx', 'connect_twilio', 'portal', 'website'],
    'data': [
        # Security: groups → ACLs → record rules
        'security/connect_portal_groups.xml',
        'security/ir.model.access.csv',
        'security/connect_portal_rules.xml',
        # Wizards
        'wizard/connect_portal_agent_invite_views.xml',
        # Portal pages + dropdown link
        'views/connect_portal_templates.xml',
    ],
    'assets': {
        'web.assets_frontend': [
            'connect_portal/static/src/css/portal.css',
            'connect_portal/static/src/components/portal_shell/*.js',
            'connect_portal/static/src/components/portal_shell/*.xml',
            'connect_portal/static/src/components/voicemail/*.js',
            'connect_portal/static/src/components/voicemail/*.xml',
            # Shared agent components, authored once and compiled here into the
            # frontend bundle too: connect's queue engine supplies them, and
            # connect_twilio supplies the chat panel.
            'connect/static/src/queue/core/common/activity/agent_activity_service.js',
            'connect/static/src/queue/core/common/activity/activity.js',
            'connect/static/src/queue/core/common/activity/activity.xml',
            'connect/static/src/queue/core/common/activity/activity.scss',
            'connect/static/src/queue/core/common/work_console/work_console.js',
            'connect/static/src/queue/core/common/work_console/work_console.xml',
            'connect/static/src/queue/core/common/work_console/work_console.scss',
            'connect_twilio/static/src/queue/chat_panel/chat_panel.js',
            'connect_twilio/static/src/queue/chat_panel/chat_panel.xml',
            'connect_twilio/static/src/queue/chat_panel/chat_panel.scss',
            'connect/static/src/queue/core/common/email_panel/email_panel.js',
            'connect/static/src/queue/core/common/email_panel/email_panel.xml',
            'connect/static/src/queue/core/common/email_panel/email_panel.scss',
            'connect_portal/static/src/components/cti/*.js',
            'connect_portal/static/src/components/console/*.js',
            'connect_portal/static/src/components/console/*.xml',
            'connect_portal/static/src/components/floating/*.js',
            'connect_portal/static/src/components/floating/*.xml',
        ],
        'web.assets_unit_tests': [
            'connect_portal/static/tests/**/*.test.js',
        ],
        # The hoot setup bundle does not include web.assets_frontend, so the
        # framework-neutral source-under-test must be exposed here or the unit
        # tests fail to import it (and silently read as green). Precedent:
        # website's web.assets_unit_tests_setup.
        'web.assets_unit_tests_setup': [
            'connect_portal/static/src/components/cti/cti_bus.js',
        ],
        'web.assets_tests': [
            'connect_portal/static/tests/tours/**/*.js',
        ],
    },
    'installable': True,
    'application': False,
    'auto_install': False,
}
