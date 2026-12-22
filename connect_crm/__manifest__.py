# -*- encoding: utf-8 -*-
{
    'name': 'Twilio Odoo CRM integration',
    'version': '19.0.1.0.15',
    'author': 'Oduist, Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Twilio Odoo CRM integration',
    'description': "",
    'depends': ['crm', 'utm', 'connect', 'connect_pbx', 'connect_twilio'],
    'data': [
        'security/webhook.xml',
        'views/crm_lead.xml',
        'views/call.xml',
        'views/utm.xml',
        'views/settings.xml',

    ],
    'demo': [],
    'installable': True,
    'application': False,
    'auto_install': False,
    'images': ['static/description/logo.png'],
    'assets': {
        'web.assets_backend': [
            'connect_crm/static/src/services/active_calls/*',
        ],
    }
}
