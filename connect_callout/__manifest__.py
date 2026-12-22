
# -*- encoding: utf-8 -*-
{
    'name': 'Connect Callout module',
    'version': '19.0.1.6.1',
    'author': 'Oduist, Harrison Consulting, LLC',
    'price': 0,
    'currency': 'EUR',
    'maintainer': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Connect Callout module',
    'description': "",
    'depends': ['connect', 'connect_pbx', 'connect_twilio'],
    'data': [
        # Security
        'security/ir.model.access.csv',
        'security/admin.xml',
        'security/user.xml',
        'security/user_record_rules.xml',
        # Data
        'data/audio.xml',
        # Views
        'views/callout.xml',
        # Wizard
        'wizard/manage_partner_callout.xml',
    ],
    'demo': [],
    'installable': True,
    'application': False,
    'auto_install': False,
    'images': ['static/description/logo.png'],
    'assets': {
        'web.assets_backend': [
            '/connect_callout/static/src/components/phone/phone/*',
            '/connect_callout/static/src/components/phone/callouts/*',
            '/connect_callout/static/src/services/active_calls/*',
        ],
        'web.assets_tests': [
            '/connect_callout/static/tests/tours/phone_composition_tour.js',
        ],
    },
}
