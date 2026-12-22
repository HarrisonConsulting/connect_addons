
# -*- encoding: utf-8 -*-
{
    'name': 'Connect AI module',
    'version': '1.0.7',
    'author': 'Oduist, Harrison Consulting, LLC',
    'price': 0,
    'currency': 'EUR',
    'maintainer': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Connect AI module',
    'description': "",
    'depends': ['connect'],
    'data': [
        # Data
        'data/query_prompt.xml',
        # Security
        'security/admin.xml',
        'security/user.xml',
        'security/user_record_rules.xml',
        # Views
        'views/menu.xml',
        'views/query.xml',
        'views/query_prompt.xml',
        'views/query_source.xml',
    ],
    'demo': [],
    'installable': True,
    'application': False,
    'auto_install': False,
    'images': ['static/description/logo.png'],
}
