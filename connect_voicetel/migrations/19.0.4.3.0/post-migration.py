"""Drop the VoiceTel legacy tables that hold no row. The three holding carrier identities stay."""
from odoo.addons.connect_voicetel import hooks


def migrate(cr, version):
    if not version:
        return
    hooks.drop_empty_legacy_tables(cr)
