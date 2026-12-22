# -*- coding: utf-8 -*-
"""The VoiceTel account on the standard Settings screen.

The Account SID is an ordinary parameter. The API key has no config_parameter=
field, because Settings would send it to the browser each time it opens: the
input only carries what was typed as far as set_values. Nothing here rewrites the
old column or connect.voicetel_* mirror, so on an upgraded database they stay until
the governed migration, and the status words say which one is in use.
"""
import logging

from psycopg2 import errors

from odoo import api, fields, models
from odoo.exceptions import AccessError

from .credentials import PARAMETERS

_logger = logging.getLogger(__name__)

INPUT = 'connect_voicetel_api_key_input'
# The request is retried on these with the same row, so the input must survive.
RETRIED = (errors.SerializationFailure, errors.DeadlockDetected, errors.LockNotAvailable)
STATUS = {
    'parameter': 'Saved here, and this is the one in use.',
    'both': 'Saved here, and this is the one in use. An older value from before this '
            'screen is also on this database, and it is not being used.',
    'legacy': 'An older value from before this screen is in use. Save one here and it takes over.',
    False: 'Not saved.',
}


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    connect_voicetel_account_sid = fields.Char(
        # res.config.settings is one model for every app, and "Account SID" is already taken.
        string='VoiceTel account SID',
        config_parameter='connect_voicetel.account_sid',
        help='The account name VoiceTel gave you. It starts with AC.')
    connect_voicetel_api_key_input = fields.Char(
        # "API key" is already taken on this same model.
        string='VoiceTel API key', groups='base.group_system', copy=False, prefetch=False,
        help='Typed here and saved as a system parameter. It is never shown again. '
             'Leave this empty to keep what is saved.')
    connect_voicetel_sid_status = fields.Char(
        string='Account SID status', compute='_compute_connect_voicetel_status',
        help='Whether an Account SID is saved, and which one VoiceTel calls use.')
    connect_voicetel_key_status = fields.Char(
        string='API key status', compute='_compute_connect_voicetel_status',
        help='Whether an API key is saved, and which one VoiceTel calls use.')
    connect_voicetel_key_saved = fields.Boolean(
        string='API key saved here', compute='_compute_connect_voicetel_status',
        help='Whether this screen has saved an API key that can be removed.')

    @api.depends_context('uid')
    def _compute_connect_voicetel_status(self):
        source = self.env['connect.settings'].sudo()._voicetel_credential_source
        sid, key = source('voicetel_account_sid'), source('voicetel_api_key')
        for rec in self:
            rec.connect_voicetel_sid_status = STATUS[sid]
            rec.connect_voicetel_key_status = STATUS[key]
            rec.connect_voicetel_key_saved = key in ('parameter', 'both')

    def _connect_voicetel_check_admin(self):
        """The real person. sudo changes nothing."""
        actor = self.env.user.with_user(self.env.uid)
        if not actor.has_group('base.group_system'):
            raise AccessError('Only a system administrator can change the VoiceTel API key.')

    def set_values(self):
        super().set_values()
        for rec in self.sudo():
            typed = (rec[INPUT] or '').strip()
            if typed:
                self._connect_voicetel_check_admin()
                # On a key Vault owns this refuses, and that message reaches the person.
                self.env['ir.config_parameter'].sudo().set_param(PARAMETERS['voicetel_api_key'], typed)
            if rec[INPUT]:
                rec.write({INPUT: False})

    def execute(self):
        # The web client stores the form and calls execute in two requests, so a
        # failure here would roll the blanking back and leave the typed key in a
        # committed row until it expires.
        typed = any(rec[INPUT] for rec in self.sudo())
        try:
            return super().execute()
        except RETRIED:
            raise
        except Exception:
            if typed:
                self._connect_voicetel_scrub_input()
            raise

    def _connect_voicetel_scrub_input(self):
        ids = self.ids
        self.env.cr.rollback()
        try:
            with self.env.registry.cursor() as cr:
                cr.execute('UPDATE res_config_settings SET connect_voicetel_api_key_input = NULL '
                           'WHERE id = ANY(%s)', [ids])
        except Exception:
            _logger.warning('The settings form still holds a typed VoiceTel API key until its row expires.')

    def action_connect_voicetel_remove_key(self):
        """Delete the parameter. An older key on this database then takes over, which the status says."""
        self.ensure_one()
        self._connect_voicetel_check_admin()
        self.env['ir.config_parameter'].sudo().set_param(PARAMETERS['voicetel_api_key'], False)
        self.sudo().write({INPUT: False})
        return {'type': 'ir.actions.client', 'tag': 'reload'}
