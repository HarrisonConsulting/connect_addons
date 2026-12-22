# -*- encoding: utf-8 -*-
{
    'name': 'Connect Enterprise module',
    'version': '1.2.16',
    'author': 'Oduist, Harrison Consulting, LLC',
    'price': 0,
    'currency': 'EUR',
    'maintainer': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Connect Enterprise module',
    'description': "",
    'depends': ['connect', 'connect_twilio', 'connect_pbx', 'mail'],
    'data': [
        # Security
        'security/admin.xml',
        'security/user.xml',
        # Views
        'views/message.xml',
        'views/settings.xml',
        'views/res_config_settings_views.xml',
        'views/user.xml',
        'views/call.xml',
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
