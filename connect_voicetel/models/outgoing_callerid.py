# -*- coding: utf-8 -*-
import logging
from voiceml.exceptions import ApiError

from odoo import fields, models, api
from odoo.models import Constraint
from odoo.exceptions import ValidationError
from odoo.addons.connect.models.settings import debug
from .settings import format_connect_response

logger = logging.getLogger(__name__)


class OutgoingCallerID(models.Model):
    _name = 'connect.voicetel.outgoing_callerid'
    _inherit = ['connect.callerid.mixin']
    _description = 'VoiceTel Outgoing CallerId'
    _order = 'number'
    _rec_names_search = ['number', 'friendly_name']

    callerid_users = fields.One2many(
        comodel_name='connect.user',
        inverse_name='voicetel_outgoing_callerid', string='callerId Users',
        help='Users who call out with this caller ID.')

    _number_uniq = Constraint('UNIQUE(number)', 'This number is already used!')

    @api.private
    def sync_outgoing_callerid(self, callerid_type, client=None):
        """Mirror verified caller IDs ('outgoing_callerid') or owned numbers.

        Same guards as the number sync: complete fetch first (the SDK
        iter() is a generator), a savepoint per record, no removal when
        the account returned nothing or half or more of the held rows
        would go, and a sync-driven removal never deletes on VoiceTel.
        """
        settings = self.env['connect.settings']
        client = client or settings.get_voicetel_client()
        if callerid_type == 'outgoing_callerid':
            numbers = list(client.outgoing_caller_ids.iter())
        elif callerid_type == 'number':
            numbers = list(client.incoming_phone_numbers.iter())
        else:
            numbers = []
        seen = set()
        failures = []
        for number in numbers:
            seen.add(number.sid)
            try:
                with self.env.cr.savepoint():
                    self._sync_one_callerid(client, callerid_type, number)
            except Exception as e:
                logger.exception('VoiceTel caller ID sync failed for %s', number.sid)
                failures.append('{}: {}'.format(
                    number.phone_number, format_connect_response(e)))
        held = self.search([('callerid_type', '=', callerid_type), ('sid', '!=', False)])
        to_remove = held.filtered(lambda r: r.sid not in seen)
        if to_remove:
            if not seen or len(to_remove) * 2 >= len(held):
                settings.connect_notify(
                    title='VoiceTel Sync', warning=True, sticky=True,
                    message='Caller ID removal skipped ({}): VoiceTel returned '
                            '{} and {} of the {} held in Odoo would be '
                            'removed.'.format(callerid_type, len(seen),
                                              len(to_remove), len(held)),
                )
            else:
                debug(self, 'Removing {} CallerIds: {}'.format(
                    callerid_type, to_remove.mapped('number')))
                to_remove.with_context(voicetel_sync_unlink=True).unlink()
        if failures:
            settings.connect_notify(
                title='VoiceTel Sync', warning=True, sticky=True,
                message='{} caller ID update(s) failed: {}'.format(
                    len(failures), '; '.join(failures)),
            )

    def _sync_one_callerid(self, client, callerid_type, number):
        existing_number = self.search([('sid', '=', number.sid)])
        if not existing_number:
            existing_number = self.search([('number', '=', number.phone_number)])
        data = {
            'sid': number.sid,
            'callerid_type': callerid_type,
            'number': number.phone_number,
            'friendly_name': number.friendly_name,
        }
        if self.search_count([]) == 0:
            data['is_default'] = True
        if callerid_type == 'outgoing_callerid':
            data['status'] = 'validated'
        if not existing_number:
            self.with_context(skip_validation=True, voicetel_sync=True).create(data)
            debug(self, 'CallerID {} ({}) created in Odoo from {}'.format(
                number.phone_number, number.friendly_name, callerid_type))
            return
        existing_number.with_context(skip_number_check=True, voicetel_sync=True).write(data)
        # An owned number's friendly_name is derived server-side from the
        # number itself and cannot be set (SDK 0.9.3+); a verified caller
        # ID takes VoiceTel's name.

    @api.model
    def sync(self):
        settings = self.env['connect.settings']
        settings._voicetel_check_admin()
        client = settings.get_voicetel_client()
        self.sync_outgoing_callerid('outgoing_callerid', client)
        self.sync_outgoing_callerid('number', client)

    @api.model
    @api.private
    def update_status(self, params):
        self = self.sudo()
        called = params.get('Called') or params.get('To')
        number = self.search([('number', '=', called),
                              ('callerid_type', '=', 'outgoing_callerid')])
        if not number:
            logger.error('Unknown validation request for number %s', called)
            return False
        if params.get('VerificationStatus') == 'success':
            number.write({'status': 'validated', 'sid': params.get('OutgoingCallerIdSid')})
        else:
            number.status = 'validation failed'
        self.env['connect.settings'].connect_reload_view(self._name)
        return True

    def validate(self):
        self.ensure_one()
        self.env['connect.settings']._voicetel_check_admin()
        if self.sid:
            raise ValidationError('Outgoing callerid is already validated!')
        status_url = self.env['connect.settings'].sudo().voicetel_webhook_url(
            'voicetel/webhook/outgoing_callerid')
        client = self.env['connect.settings'].get_voicetel_client()
        try:
            validation_request = client.outgoing_caller_ids.create(
                phone_number=self.number,
                friendly_name=self.friendly_name,
                status_callback=status_url,
            )
            self.validation_code = validation_request.validation_code
        except Exception as e:
            if isinstance(e, ApiError) and 'already verified' in str(e):
                self.unlink()
                self.sync()
                return {
                    'type': 'ir.actions.act_window',
                    'res_model': self._name,
                    'view_mode': 'list',
                    'name': 'VoiceTel Caller IDs',
                }
            else:
                logger.error('Validate request error: %s', e)
                raise ValidationError('Validate request error: {}'.format(format_connect_response(e)))

    @api.constrains('friendly_name')
    def _change_number_friendly_name(self):
        if self.env.context.get('voicetel_sync'):
            # The value came from VoiceTel; nothing to push back.
            return
        for rec in self:
            if rec.sid and rec.callerid_type == 'outgoing_callerid':
                if self.env["connect.settings"].get_param("voicetel_auto_sync"):
                    client = self.env['connect.settings'].get_voicetel_client()
                    client.outgoing_caller_ids.update(rec.sid, friendly_name=rec.friendly_name)
            elif rec.sid and rec.callerid_type == 'number':
                number = self.env['connect.voicetel.number'].search([('phone_number', '=', rec.number)])
                number.friendly_name = rec.friendly_name

    def unlink(self):
        # A sync-driven removal mirrors what VoiceTel no longer has: never
        # delete on VoiceTel from it.
        if self.env.context.get('voicetel_sync_unlink'):
            return super().unlink()
        if not self.env["connect.settings"].get_param("voicetel_auto_sync"):
            return super().unlink()
        sids = {}
        for rec in self:
            if rec.callerid_type == 'number':
                raise ValidationError('Owned numbers are managed on the VoiceML account; use the VoiceTel Sync button!')
            if rec.sid and rec.callerid_type == 'outgoing_callerid':
                sids[rec.sid] = rec.number
        res = super().unlink()
        client = self.env['connect.settings'].get_voicetel_client()
        for sid in sids.keys():
            try:
                client.outgoing_caller_ids.delete(sid)
            except Exception:
                logger.error('Could not delete outgoing callerid number %s', sids[sid])
        return res
