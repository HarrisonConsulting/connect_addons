# -*- encoding: utf-8 -*-
{
    'name': 'Connect Enqueue (retired)',
    'version': '19.0.2.0.0',
    'author': 'Oduist, Harrison Consulting, LLC',
    'maintainer': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Call queues now live in Connect; connect retires this module',
    'description': """
Call queues are part of Connect: the engine in ``connect``, the Twilio carrier in
``connect_twilio`` and the prompts in ``connect_pbx``. Updating connect hands
this module's records to them and marks it uninstalled once no installed
module depends on it.
    """,
    'depends': ['connect', 'connect_twilio', 'connect_pbx', 'connect_callout', 'queue_job', 'calendar'],
    'data': [],
    'installable': True,
    'application': False,
    'auto_install': False,
}
