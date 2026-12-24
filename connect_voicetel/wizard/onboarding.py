"""Set up VoiceTel for this database, one step at a time, in plain words.

The step, the evidence and the fingerprint are held by the server, as in the other setup
decks. The Account SID and key are saved on the Settings screen, so no value passes through
here. Checking the connection only reads. Bringing the account in changes things at VoiceTel,
so it needs its own press. This never places a call.
"""
import hashlib
import json
import logging

from voiceml.exceptions import ApiError, AuthenticationError

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..models.credentials import PARAMETERS, REST_KEY


_logger = logging.getLogger(__name__)

STEPS = [('1', '1 · Your account'), ('2', '2 · Check the connection'), ('3', '3 · Your numbers'),
         ('4', '4 · Name your phone system'), ('5', '5 · Try a call')]
INPUTS = frozenset({'system_name', 'confirm_sync'})
STARTED_OVER = 'Something changed while this was open, so setup went back to the start. Nothing was lost.'
GOOD = ('reached', 'answered')


def deck_actor(model, what):
    """The real person, who must be an active system administrator. sudo and context change nothing."""
    actor = model.env.user.with_user(model.env.uid)
    if (not model.env.is_system() or not actor.has_group('base.group_system')
            or not actor.active or actor.share or actor._is_public()):
        raise AccessError('Only a system administrator can %s.' % what)
    return actor


class VoiceTelOnboarding(models.TransientModel):
    _name = 'connect.voicetel.onboarding'
    _description = 'Set up VoiceTel'

    system_name = fields.Char(
        string='Name for your phone system', default='VoiceTel',
        help='A name your people will recognize. It is shown on the phone when someone has two lines.')
    confirm_sync = fields.Boolean(
        string='This is the database we use for real calls',
        help='Bringing your account in points your VoiceTel numbers at this database.')
    step = fields.Selection(STEPS, default='1', required=True, readonly=True,
                            help='Where this setup has got to. Only the server moves it.')
    finished = fields.Boolean(readonly=True, help='Whether this setup has been finished.')
    evidence = fields.Json(default=lambda self: {}, readonly=True,
                           help='What each step found. It holds no key.')
    binding = fields.Char(readonly=True, help='A fingerprint of what the steps were done against.')
    notice = fields.Char(readonly=True, help='Why setup went back to the start, if it did.')
    summary = fields.Text(compute='_compute_summary', string='So far',
                          help='What each step found, in words.')
    account_saved = fields.Boolean(compute='_compute_found', string='Account saved',
                                   help='Whether an Account SID and an API key are saved.')
    number_count = fields.Integer(compute='_compute_found', string='Numbers here',
                                  help='How many VoiceTel numbers this database knows about.')
    system_found = fields.Char(compute='_compute_found', string='Your phone system',
                               help='The name of the phone system people get their lines on, if there is one.')

    def _actor(self):
        return deck_actor(self, 'set up VoiceTel')

    def _authorize(self, steps=None):
        self.ensure_one()
        actor = self._actor()
        real = self.with_user(actor)
        real.check_access('read')
        real.check_access('write')
        if self.create_uid != actor:
            raise AccessError('Use your own setup window.')
        if steps and self.step not in steps:
            raise UserError('This is not available at this step.')
        return real

    @api.model_create_multi
    def create(self, vals_list):
        self._actor()
        for vals in vals_list:
            if set(vals) - INPUTS:
                raise AccessError('Setup progress is kept by the server.')
        # Explicit values defeat default_step and default_evidence sent in the context.
        records = super().create([dict(vals, step='1', finished=False, evidence={}, binding=False, notice=False)
                                  for vals in vals_list])
        for record in records:
            record._authorize()
            record._store({'binding': record._fingerprint()})
        return records

    def write(self, vals):
        if set(vals) - INPUTS:
            raise AccessError('Setup progress is kept by the server.')
        for record in self:
            record._authorize()
            record._fresh()
        return super().write(vals)

    def _store(self, vals):
        return super(VoiceTelOnboarding, self).write(vals)

    def _account_saved(self):
        source = self.env['connect.settings'].sudo()._voicetel_credential_source
        return bool(source('voicetel_account_sid') and source('voicetel_api_key'))

    def _numbers(self):
        return self.env['connect.voicetel.number'].sudo().search_count([])

    def _system(self):
        return self.env['connect.tool'].sudo().search([('adapter', '=', 'voicetel')], order='id', limit=1)

    @api.depends('evidence', 'step')
    def _compute_found(self):
        for record in self:
            record.account_saved = record._account_saved()
            record.number_count = record._numbers()
            record.system_found = record._system().name

    @api.depends('evidence')
    def _compute_summary(self):
        for record in self:
            record.summary = '\n'.join(
                '%s: %s' % (label, (record.evidence or {}).get(step, {}).get('note', 'not done yet'))
                for step, label in STEPS)

    def _fingerprint(self):
        source = self.env['connect.settings'].sudo()._voicetel_credential_source
        # Dates, not values: this holds nothing that could give the key away.
        rows = self.env['ir.config_parameter'].sudo().search_read(
            [('key', 'in', [key for name, key in PARAMETERS.items() if name != REST_KEY])], ['key', 'write_date'], order='key')
        data = [source('voicetel_account_sid'), source('voicetel_api_key'),
                [(row['key'], str(row['write_date'])) for row in rows]]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _rewind(self, step):
        evidence = {key: value for key, value in (self.evidence or {}).items() if int(key) < int(step)}
        self._store({'step': step, 'evidence': evidence, 'binding': self._fingerprint(),
                     'finished': False, 'notice': False})

    def _fresh(self):
        if self.binding and self.binding != self._fingerprint():
            self._rewind('1')
            self._store({'notice': STARTED_OVER})
            return False
        return True

    def _record(self, step, status, note):
        evidence = dict(self.evidence or {})
        evidence[step] = {'status': status, 'note': note,
                          'time': fields.Datetime.to_string(fields.Datetime.now())}
        self._store({'evidence': evidence, 'binding': self._fingerprint(), 'notice': False})

    def _open(self):
        return {'type': 'ir.actions.act_window', 'name': 'Set up VoiceTel', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'views': [(False, 'form')], 'target': 'new'}

    def action_continue(self):
        self._authorize(steps=('1', '2', '3', '4'))
        if not self._fresh():
            return self._open()
        if self.step == '1':
            if not self._account_saved():
                raise UserError('Save your Account SID and API key on the Settings screen first, '
                                'under Connect, then open this again.')
            self._record('1', 'saved', 'Your Account SID and API key are saved.')
        elif self.step == '2':
            if (self.evidence or {}).get('2', {}).get('status') not in GOOD:
                raise UserError('Press Check the connection first. Setup continues once VoiceTel has answered.')
        elif self.step == '3':
            count = self._numbers()
            if not count:
                raise UserError('Connect has no VoiceTel numbers yet. Bring your account in first, '
                                'or ask VoiceTel to add a number to it.')
            self._record('3', 'found', 'Connect knows about %s number(s).' % count)
        else:
            tool = self._system()
            if not tool:
                name = (self.system_name or '').strip()
                if not name:
                    raise UserError('Give your phone system a name.')
                # No company: this database has one VoiceTel account, shared by all its companies.
                tool = self.env['connect.tool'].sudo().create(
                    {'name': name, 'adapter': 'voicetel', 'company_id': False})
            self._record('4', 'named', 'Your phone system is called %s.' % tool.name)
        self._store({'step': str(int(self.step) + 1), 'notice': False})
        return self._open()

    def action_back(self):
        self._authorize(steps=('2', '3', '4', '5'))
        if self._fresh():
            self._rewind(str(int(self.step) - 1))
        return self._open()

    def action_check_connection(self):
        """Ask VoiceTel for the balance and throw the answer away. Nothing changes on either side."""
        self._authorize(steps=('2',))
        if not self._fresh():
            return self._open()
        try:
            self.env['connect.settings'].sudo().get_voicetel_client().balance.fetch()
        except AuthenticationError:
            self._record('2', 'refused', 'VoiceTel did not accept this Account SID and API key. '
                                         'Check them on the Settings screen.')
        except ApiError as error:
            if error.status_code == 404:
                self._record('2', 'answered', 'VoiceTel answered, but has no balance to read for this '
                                              'account, so this does not prove the key is right.')
            else:
                self._record('2', 'failed', 'VoiceTel answered with an error. Try again, or ask VoiceTel.')
        except Exception as error:
            _logger.warning('VoiceTel connection check failed: %s', type(error).__name__)
            self._record('2', 'failed', 'Connect could not reach VoiceTel. Nothing was changed. '
                                        'Try again, or ask VoiceTel.')
        else:
            self._record('2', 'reached', 'VoiceTel accepted your Account SID and API key.')
        return self._open()

    def action_bring_in_account(self):
        """The one step here that changes things at VoiceTel, so it is asked for and confirmed."""
        self._authorize(steps=('3',))
        if not self._fresh():
            return self._open()
        if not self.confirm_sync:
            raise UserError('Tick the box first. Bringing your account in points your VoiceTel numbers at this database.')
        settings = self.env['connect.settings'].sudo()
        if not settings.get_param('api_url'):
            raise UserError('Connect does not know this database\'s web address yet, so VoiceTel could not reach it. '
                            'Open this database from its real web address and try again.')
        settings.voicetel_sync()
        self._store({'confirm_sync': False})
        self._record('3', 'asked', 'Your account was brought in. Connect now knows about %s number(s). '
                                   'If any part went wrong, a message says which.' % self._numbers())
        return self._open()

    def action_finish(self):
        self._authorize(steps=('5',))
        if self._fresh():
            self._record('5', 'not checked', 'Not checked here. Connect cannot tell from this screen whether a call worked.')
            self._store({'finished': True})
        return self._open()
