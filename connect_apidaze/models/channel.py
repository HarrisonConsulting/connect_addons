from odoo import api, models
from odoo.addons.connect.models.channel import SOFTPHONE_RECORDING_OFF
from odoo.exceptions import UserError

from ..tools.client import ProviderError
from ..tools.policy import recording_id, recording_ids


class Channel(models.Model):
    _inherit = 'connect.channel'

    @api.model
    def _softphone_hangup_apidaze(self, payload):
        return self.env['connect.settings']._apidaze_end_call(payload.get('call_ref'))

    def _recording_face(self, row, state, payload, error=''):
        """What a browser may see about a recording: a local id and a local path, nothing else."""
        return {
            'supported': True,
            'state': state,
            'recording_ref': str(row.id) if row else '',
            'recording_path': row._browser_path() if row else '',
            'error': error or '',
            'channel_sid': (payload or {}).get('channel_sid') or '',
        }

    def _recording_row(self, intent):
        return self.env['connect.apidaze.recording'].sudo().search([
            ('intent_id', '=', intent.id), ('kind', '=', 'call')], order='id desc', limit=1)

    @api.model
    def _softphone_recording_start_apidaze(self, payload):
        """Ask for a recording of the caller's own live call. Refuses unless the company allows it."""
        if not self.env.company.sudo().connect_panel_recording:
            raise UserError(SOFTPHONE_RECORDING_OFF)
        intent = self.env['connect.settings']._apidaze_own_call(payload.get('channel_sid'))

        def ready(env):
            rec = env['connect.apidaze.intent']._row(intent.id)
            words = rec._live_refusal()
            if words:
                raise UserError(words)
            return rec.sid
        sid = self.env['connect.apidaze.intent']._transaction(ready)
        try:
            ref = recording_id(intent._custody_client().start_recording(sid))
        except ProviderError:
            raise UserError('Connect could not start a recording, so nothing was kept.') from None

        def keep(env):
            rec = env['connect.apidaze.intent'].browse(intent.id)
            row = env['connect.apidaze.recording'].sudo().create({
                'company_id': rec.company_id.id, 'intent_id': rec.id, 'carrier_ref': ref, 'kind': 'call'})
            call = env['connect.call'].sudo().search([('apidaze_intent_id', '=', rec.id)], limit=1)
            if call:
                row.call_id = call.id
                call.apidaze_recording_id = row.id
            return row.id
        row = self.env['connect.apidaze.recording'].sudo().browse(
            self.env['connect.apidaze.intent']._transaction(keep))
        return self._recording_face(row, 'on', payload)

    @api.model
    def _softphone_recording_stop_apidaze(self, payload):
        """Stop a recording. The company flag can be off: a person must still be able to end one."""
        intent = self.env['connect.settings']._apidaze_own_call(payload.get('channel_sid'))

        def ready(env):
            rec = env['connect.apidaze.intent']._row(intent.id)
            words = rec._live_refusal()
            if words:
                raise UserError(words)
            return rec.sid
        sid = self.env['connect.apidaze.intent']._transaction(ready)
        try:
            intent._custody_client().stop_recording(sid)
        except ProviderError:
            raise UserError('Connect could not stop the recording.') from None
        row = self._recording_row(intent)
        if row:
            row.sudo().stopped = True
        return self._recording_face(row, 'stopped', payload)

    @api.model
    def _softphone_recording_state_apidaze(self, payload):
        """The local recording, if any. A list from the carrier is read for its names and then dropped."""
        if not self.env.company.sudo().connect_panel_recording:
            return dict(self._softphone_recording_unsupported(), state='off', error=SOFTPHONE_RECORDING_OFF)
        intent = self.env['connect.settings']._apidaze_own_call(payload.get('channel_sid'))
        row = self._recording_row(intent)
        if not intent._live_refusal() and intent.sid:
            try:
                recording_ids(intent._custody_client().recordings(intent.sid))
            except ProviderError:
                pass
        state = 'off' if not row else ('stopped' if row.stopped else 'on')
        return self._recording_face(row, state, payload)

    @api.model
    def _softphone_capabilities_narrow(self, provider, caps):
        """This line offers recording and nothing else: it has no hold, forward, pause or resume."""
        caps = super()._softphone_capabilities_narrow(provider, caps)
        if provider != 'apidaze':
            return caps
        return {action: bool(offered and action.startswith('recording_')) for action, offered in caps.items()}
