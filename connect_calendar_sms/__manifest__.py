{
    'name': 'Connect Calendar SMS',
    'version': '19.0.1.0.0',
    'category': 'Phone',
    'summary': 'Text attendees when a meeting moves or is cancelled, through Connect',
    'description': """
When a calendar event's start, end or location changes, or the event is
cancelled, the attendees who have not declined get a text through Odoo's SMS
pipeline, marked transactional. It applies to companies whose SMS provider is
"Send via Connect" (Textable), so the notice goes out behind the Textable send
gate, and installs on its own when Connect Textable and Calendar SMS are both
installed.
""",
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['connect_textable', 'calendar_sms'],
    'data': [
        'data/sms_template_data.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': True,
}
