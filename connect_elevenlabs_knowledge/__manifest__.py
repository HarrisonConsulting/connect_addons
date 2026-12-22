{
    'name': 'Connect Elevenlabs Knowledge',
    'description': """Integrate Elelvenlabs Knowledge""",
    'version': '19.0.1.1.1',
    'category': 'Phone',
    'author': 'Oduist, Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'installable': True,
    'application': False,
    'auto_install': False,
    'depends': [ 'connect', 'connect_elevenlabs'],
    'data': [
        # Security
        'security/admin.xml',
        'security/user.xml',
        # Views
        'views/agent.xml',
        'views/knowledge.xml',
        'views/settings.xml',
    ],
    'demo': [],
    'images': ['static/description/logo.png'],
}
