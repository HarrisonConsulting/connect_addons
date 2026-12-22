"""Turn the card guard on for an existing install, without scanning every call.

Scanning sends audio to the transcription provider, which an upgrade must not
start by itself. Each value is written to the settings row and to
ir.config_parameter, so get_param cannot fall back to the field default. A
value already stored is left as it is. Existing recordings stay not scanned.
"""
from odoo import SUPERUSER_ID, api

VALUES = {
    'card_guard': True,
    'card_guard_scan_all': False,
    'redaction_fill': 'tone',
}


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    settings = env['connect.settings'].search([], limit=1)
    assert settings, 'connect.settings row is missing'
    stored = env['ir.config_parameter'].search([
        ('key', 'in', [settings._icp_key(name) for name in VALUES])]).mapped('key')
    values = {
        name: value for name, value in VALUES.items()
        if settings._icp_key(name) not in stored}
    if values:
        settings.write(values)
