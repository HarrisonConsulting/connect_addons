from odoo import fields, models


class Call(models.Model):
    _inherit = 'connect.call'

    apidaze_recording_id = fields.Many2one(
        'connect.apidaze.recording', string='Stored recording', index=True, ondelete='set null',
        help='The recording Connect keeps for this call. The player uses Connect, never the phone service.')

    def _link_apidaze_voicemail(self, inbound):
        """Point this call at one local message row. A player address is that row's path."""
        self.ensure_one()
        inbound.ensure_one()
        call = self.sudo()
        if call.apidaze_recording_id:
            return call.apidaze_recording_id
        row = self.env['connect.apidaze.recording'].sudo().create({
            'company_id': inbound.company_id.id,
            'call_id': call.id,
            'inbound_id': inbound.id,
            'kind': 'voicemail',
        })
        call.apidaze_recording_id = row
        if not (call.voicemail_url or '').startswith('/'):
            call.voicemail_url = row._browser_path()
        return row
