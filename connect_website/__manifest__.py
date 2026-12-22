{
    'name': 'Connect Website',
    'description': """Let's talk. One click call using Twilio""",
    'version': '19.0.1.0.10',
    'category': 'Phone',
    'author': 'Oduist',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'installable': True,
    'application': False,
    'auto_install': False,
    'depends': ['website', 'connect', 'connect_twilio'],
    'data': [
        # Views
        'views/settings.xml',
        # Snippets
        'views/snippets/s_connect_button.xml',
        'views/snippets/snippets.xml',
    ],
    'demo': [],
    'images': ['static/description/logo.png'],
}
