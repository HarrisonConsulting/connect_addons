# -*- coding: utf-8 -*-
"""Fail the upgrade unless every VoiceTel routing field row, column and
selection row the pre-migration stashed is still there, no table holds fewer
rows, and each field and selection row still carries an xmlid loaded by this
upgrade. The check sees the database before Odoo's _process_end."""
from odoo.addons.connect.models.routing.continuity import verify


def migrate(cr, version):
    if not version:
        return
    verify(cr, 'connect_voicetel')
