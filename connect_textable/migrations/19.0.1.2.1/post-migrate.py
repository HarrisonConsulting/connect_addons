from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    # The old Configure menu is noupdate; archive it explicitly on upgrade.
    api.Environment(cr, SUPERUSER_ID, {})['connect.settings']._textable_sync_configure_menu()
