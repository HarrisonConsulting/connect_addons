{
    'name': 'Connect Notifications',
    'version': '19.0.1.0.0',
    'category': 'Phone',
    'summary': 'Receive Odoo notifications and calendar reminders as text messages through Connect',
    'description': """
Each internal user can choose to get their Odoo notifications as text messages,
sent through whichever Connect messaging carrier is installed.

* Chatter messages and direct messages are queued as short plain texts.
* Calendar reminders for events the user attends can be texted too.
* A queue records every text with an honest state; an unknown outcome is
  never sent again by itself.
""",
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['connect', 'mail', 'calendar'],
    'data': [
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/res_users_views.xml',
        'views/res_config_settings_views.xml',
        'views/notification_text_views.xml',
        'views/menu.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}
