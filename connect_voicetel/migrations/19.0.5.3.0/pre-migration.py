# -*- coding: utf-8 -*-
"""Snapshot the VoiceTel routing tables before their shared fields move onto the
connect mixins, so the end-migration can prove nothing about them changed.

No xmlid needs writing: a field keeps the xmlid of the module that created
its model (odoo/addons/base/models/ir_model.py:1276), and a selection value
gains the declaring module's xmlid before _process_end drops the old one
only because the record has another (ir_model.py:1620-1626, 2710-2718).
"""
from odoo.addons.connect.models.routing.continuity import stash

# Every field of the VoiceTel routing models now declared on a connect mixin.
MOVED = {
    'connect.voicetel.exten': (
        'name', 'number', 'model', 'model_friendly', 'res_id', 'dst_name', 'dialplan',
    ),
    'connect.voicetel.callflow': (
        'name', 'language', 'voice', 'gather_input', 'gather_input_type',
        'gather_timeout', 'gather_hints', 'prompt_message', 'invalid_input_message',
        'gather_digits', 'ring_users', 'record_calls', 'voicemail_prompt',
        'voicemail_enabled',
    ),
    'connect.voicetel.number': (
        'phone_number', 'friendly_name', 'user', 'is_ignored', 'sid',
    ),
    'connect.voicetel.outgoing_callerid': (
        'name', 'friendly_name', 'number', 'callerid_type', 'is_default', 'sid',
        'status', 'validation_code',
    ),
    'connect.voicetel.user_callflow': (
        'user', 'prio', 'callflow_type',
    ),
    'connect.voicetel.message_configuration': (
        'destination', 'default_values',
    ),
}


def migrate(cr, version):
    if not version:
        return
    stash(cr, 'connect_voicetel', MOVED)
