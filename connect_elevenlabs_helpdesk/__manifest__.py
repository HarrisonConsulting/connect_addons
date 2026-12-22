# -*- encoding: utf-8 -*-

{
    'name': 'Connect Elevenlabs Helpdesk',
    'version': '19.0.1.0.3',
    'author': 'Oduist, Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'AI Helpdesk Ticket Management',
    'description': "AI Helpdesk Ticket Management via Elevenlabs Voice AI",
    "depends": ['connect_elevenlabs', 'connect_helpdesk'],
    'data': [
        'security/webhook.xml',
        'data/tools.xml',
        'data/agent_templates.xml',
    ],
    'demo': [
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
    'images': ['static/description/icon.png'],
}
