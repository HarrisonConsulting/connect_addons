"""Give the voicemails that were transcribed before this release a state.

The state is backfilled from facts only. A voicemail with a transcription error
is failed. One with transcript text is transcribed. Nothing else is written: a
voicemail that never ran has no state, and only a transcription route that looked
at the audio can determine speech.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    cr.execute(
        """
        UPDATE connect_call
           SET voicemail_transcription_state = 'failed'
         WHERE voicemail_transcription_state IS NULL
           AND COALESCE(voicemail_transcription_error, '') <> ''
        """
    )
    failed = cr.rowcount
    cr.execute(
        """
        UPDATE connect_call
           SET voicemail_transcription_state = 'transcribed'
         WHERE voicemail_transcription_state IS NULL
           AND btrim(COALESCE(voicemail_transcript, '')) <> ''
        """
    )
    _logger.info('Voicemail transcription state backfilled: %s failed, %s transcribed', failed, cr.rowcount)
