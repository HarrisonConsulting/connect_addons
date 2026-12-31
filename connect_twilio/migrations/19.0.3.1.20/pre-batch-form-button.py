"""Point the stored batch transcription view at the button the recording form has.

Loading the recording form validates the stored views of this module that extend
it, before their own files are read. A stored batch view that names the earlier
button stops the upgrade there.
"""


def migrate(cr, version):
    cr.execute("""
        UPDATE ir_ui_view view
           SET arch_db = replace(view.arch_db::text, 'get_transcript', 'action_transcribe')::jsonb
          FROM ir_model_data data
         WHERE data.model = 'ir.ui.view'
           AND data.res_id = view.id
           AND data.module = 'connect_twilio'
           AND data.name = 'twilio_batch_form'
           AND view.arch_db::text LIKE '%get_transcript%'
    """)
