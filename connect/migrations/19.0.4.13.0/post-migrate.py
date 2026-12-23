"""Link each voicemail that plays one of our recordings to that recording."""


def migrate(cr, version):
    cr.execute(r"""
        UPDATE connect_call AS call
           SET voicemail_recording_id = recording.id
          FROM connect_recording AS recording
         WHERE call.voicemail_recording_id IS NULL
           AND recording.id::text = COALESCE(
               substring(call.voicemail_url FROM '^/connect/recording/([0-9]+)$'),
               substring(call.voicemail_url FROM '^/web/content\?model=connect\.recording&id=([0-9]+)&'))
    """)
