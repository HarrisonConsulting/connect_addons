# -*- coding: utf-8 -*-
{
    'name': 'Connect Learning',
    'version': '19.0.1.1.0',
    'category': 'Phone',
    'summary': 'Classifiers and call clusters built inside your database',
    'description': """
Train small classifiers on your own transcripts, inside your own database.

The first one finds card data in transcripts and masks it, on top of the
rule detector in Connect. It can only add redactions. Reviewers correct it,
a gate decides which version is used, and tools apply the current version to
calls already stored.

Calls are grouped into clusters by how they went and what was said, with
service metrics over the groups.
""",
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['connect', 'queue_job'],
    'external_dependencies': {'python': ['numpy']},
    'data': [
        'security/groups.xml',
        'security/ir.model.access.csv',
        'security/record_rules.xml',
        'data/queue_job_channel_data.xml',
        'data/ir_cron_data.xml',
        'views/learning_model_views.xml',
        'views/learning_run_views.xml',
        'views/learning_redaction_views.xml',
        'views/learning_feedback_views.xml',
        'views/recording_views.xml',
        'views/call_views.xml',
        'wizard/learning_backfill_views.xml',
        'views/res_config_settings_views.xml',
        'views/cluster_views.xml',
        'views/service_metrics_views.xml',
        'views/menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'connect_learning/static/src/span_picker/*',
        ],
        'web.assets_tests': [
            'connect_learning/static/tests/tours/*.js',
        ],
    },
    'post_init_hook': 'post_init_hook',
    'installable': True,
    'application': False,
}
