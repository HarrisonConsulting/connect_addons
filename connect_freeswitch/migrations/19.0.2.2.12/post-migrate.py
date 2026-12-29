"""Record the gateways a running switch already holds, so that the next save does not reload them all."""

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    api.Environment(cr, SUPERUSER_ID, {})['connect.freeswitch.gateway']._note_loaded()
