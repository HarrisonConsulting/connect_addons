# -*- coding: utf-8 -*-

{
    'name': 'Connect Desk Phones',
    'version': '19.0.1.0.3',
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Desk phones whose SIP accounts each register to a system',
    'depends': ['connect', 'product'],
    'data': [
        'security/ir.model.access.csv',
        'views/endpoint_views.xml',
        'views/caller_views.xml',
        'views/menu.xml',
    ],
    'installable': True,
    'application': False,
}
