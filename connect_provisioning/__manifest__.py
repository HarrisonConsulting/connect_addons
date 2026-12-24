{
    'name': 'Connect Numbers and Texting',
    'version': '19.0.1.0.0',
    'category': 'Phone',
    'summary': 'Get phone numbers and register for texting, behind a compliance check',
    'description': """
Numbers and texting registration for Connect.

* A "Get a number" wizard: pick who the line is for, find a number, review the
  exact payload, price and findings, and send it after a manager confirms.
* A "Register for texting" wizard: a brand prefilled from the company, a
  campaign from a template per use case, and the public pages it needs.
* A rules-as-code compliance engine whose findings are stored, with warnings a
  manager can accept for a recorded reason.
* A monthly spend cap, a request key per carrier call and polled status, so
  nobody goes back to the carrier.

Carrier work is served by adapter models in the carrier modules, found by
registry name. This module makes no carrier request itself.
""",
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['connect', 'mail'],
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'security/record_rules.xml',
        'data/ir_sequence_data.xml',
        'data/ir_cron_data.xml',
        'data/mail_activity_type_data.xml',
        'data/campaign_template_data.xml',
        'data/disclosure_template_data.xml',
        'data/registration_packet_templates.xml',
        'views/request_views.xml',
        'views/brand_views.xml',
        'views/campaign_views.xml',
        'views/campaign_template_views.xml',
        'views/disclosure_views.xml',
        'views/finding_views.xml',
        'views/res_config_settings_views.xml',
        'wizard/registration_wizard_views.xml',
        'wizard/number_wizard_views.xml',
        'wizard/manual_result_wizard_views.xml',
        'wizard/finding_accept_wizard_views.xml',
        'views/menu.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}
