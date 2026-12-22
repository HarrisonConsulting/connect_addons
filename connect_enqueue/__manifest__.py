# -*- encoding: utf-8 -*-
{
    'name': 'Connect Enqueue (retired)',
    'version': '19.0.2.0.0',
    'author': 'Oduist',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Call queues now live in Connect; this module only retires itself',
    'description': """
Call queues are part of Connect: the engine in ``connect``, the Twilio carrier in
``connect_twilio`` and the prompts in ``connect_pbx``. Updating this module
hands its records to them and marks it uninstalled once no installed module
depends on it.
    """,
    'depends': ['connect', 'connect_twilio', 'connect_pbx', 'connect_callout', 'queue_job', 'calendar'],
    'data': [],
    'installable': True,
    'application': False,
    'auto_install': False,
}
