"""Unlink each voicemail from a recording that belongs to another call."""


def migrate(cr, version):
    cr.execute("""
        UPDATE connect_call AS call
           SET voicemail_recording_id = NULL
          FROM connect_recording AS recording
         WHERE recording.id = call.voicemail_recording_id
           AND recording.call IS DISTINCT FROM call.id
    """)
