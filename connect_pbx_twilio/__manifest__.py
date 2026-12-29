# -*- encoding: utf-8 -*-

{
    'name': 'Connect PBX for Twilio',
    'version': '19.0.1.0.5',
    'author': 'Oduist, Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Audio prompts, voicemail and call park on Twilio routing',
    'description': """
Attaches the Connect PBX layer to Twilio routing: callflow prompts,
business hours and voicemail boxes, the audio cited by TwiML bodies, the
numbers, callflows and extensions the audio reachability walk starts from,
and call park over Twilio conferences.
    """,
    'depends': ['connect_pbx', 'connect_twilio'],
    'data': [
        'views/callflow.xml',
        'views/twiml.xml',
        'views/voicemail.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': True,
}
