{
    'name': 'Connect Website',
    'description': """Let's talk. One click call using Twilio""",
    'currency': 'EUR',
    'price': '0',
    'version': '1.0.10',
    'category': 'Phone',
    'live_test_url': 'https://connect-demo-18.oduist.com/',
    'author': 'Oduist',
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
