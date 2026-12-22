from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Freeze the inbound leg's network evidence onto the calls that rang before the call kept it."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    channels = env['connect.channel'].search([
        ('call.direction', '=', 'incoming'), ('call.caller_attestation', '=', False),
        ('caller_attestation', '!=', False), ('technical_direction', '=', 'inbound'),
        ('parent_channel', '=', False), ('call_type', '=', 'phone'), ('caller_pbx_user', '=', False),
    ], order='id')
    Call = env['connect.call']
    for channel in channels:
        if not channel.call.caller_attestation:
            channel.call.write(Call._caller_intel_ring_evidence(channel))
