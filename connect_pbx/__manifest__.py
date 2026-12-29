# -*- encoding: utf-8 -*-

{
    'name': 'Connect PBX',
    'version': '19.0.2.1.11',
    'author': 'Oduist, Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'category': 'Phone',
    'summary': 'Audio library, voicemail, parking, presence and schedules for every Connect carrier; installs with Connect',
    'description': """
The Harrison Consulting layer of the Connect telephony suite: the audio
library and its TTS abstraction, voices and cached utterances, voicemail
boxes and stages, call parking, queue presence, message conversations,
business-hours schedule rules, and the in-app documentation browser.

Provider modules supply routing — numbers, callflows, extensions. This
module owns everything a call SAYS and everything it leaves behind, the
prompts of every queue and campaign included. A bridge module per provider
attaches those to the provider's routing records and carries call park
over the provider.

It installs with Connect itself, whatever the carrier. Nothing here assumes
a carrier: the queue reads its prompts and wait music from the audio
fields declared here, and the voicemail inbox here lists every carrier's
voicemail calls, so a database on VoiceTel alone needs it as much as one on
Twilio. Park and its timeout cron act only on a parked call, which only a
carrier that parks can place.
    """,
    'depends': ['connect'],
    'data': [
        # Security
        'security/admin.xml',
        'security/user.xml',
        'security/webhook.xml',
        'security/user_record_rules.xml',
        'security/admin_record_rules.xml',
        # Data (post-security)
        'data/schedule_data.xml',
        'data/audio.xml',
        'data/queue_audio.xml',
        'data/callout_audio.xml',
        'data/voicemail_stage_data.xml',
        'data/mail_templates.xml',
        'data/ir_cron.xml',
        # Views
        'views/audio.xml',
        'views/voicemail_box.xml',
        'views/voicemail.xml',
        'views/park_slot.xml',
        'views/schedule.xml',
        'views/settings.xml',
        'views/user.xml',
        'views/documentation.xml',
        # Wizard
        'wizard/audio_archive_wizard_views.xml',
        'wizard/conversation_wizard_views.xml',
        # Conversation views (after wizard, references wizard action)
        'views/conversation.xml',
        'views/res_partner.xml',
        'views/queue_prompts.xml',
    ],
    'assets': {
        'web.assets_backend': [
            '/connect_pbx/static/src/widgets/audio_recorder/*',
        ],
        'web.assets_tests': [
            '/connect_pbx/static/tests/tours/**/*.js',
        ],
    },
    'installable': True,
    'application': False,
    # Installs with connect alone: connect's queue and routing read the audio
    # fields declared here for every carrier, so the two are never usefully
    # installed apart.
    'auto_install': True,
    'post_init_hook': 'post_init_hook',
}
