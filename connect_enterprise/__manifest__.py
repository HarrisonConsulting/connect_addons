# -*- encoding: utf-8 -*-
{
    'name': 'Connect Enterprise',
    'version': '19.0.1.4.8',
    'author': 'Oduist, Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Connect Enterprise module',
    'description': "",
    'depends': ['connect', 'connect_twilio', 'connect_pbx', 'connect_pbx_twilio', 'mail', 'queue_job'],
    'data': [
        # Security
        'security/admin.xml',
        'security/user.xml',
        # Data
        'data/queue_job_data.xml',
        # Views
        'views/message.xml',
        'views/settings.xml',
        'views/res_config_settings_views.xml',
        'views/user.xml',
        'views/call.xml',
        'views/voicemail.xml',
        'views/callflow.xml',
    ],
    'demo': [],
    'installable': True,
    'application': False,
    'auto_install': False,
    'images': ['static/description/logo.png'],
    'assets': {
        'web.assets_backend': [
            '/connect_enterprise/static/src/core/common/*',
        ],
    },
}
