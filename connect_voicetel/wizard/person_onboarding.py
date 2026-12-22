"""Give a person a VoiceTel line: their phone sign-in, the number people see, and the line.

Nothing is written until the last step, and then it all goes in one transaction, with the
sign-in created at VoiceTel last so that a refusal here reaches nothing there. _assign_line
never lets the new line take over from what the person uses today.
"""
import hashlib
import json
import re

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .onboarding import deck_actor


STEPS = [('1', '1 · Who'), ('2', '2 · Their phone'), ('3', '3 · Caller ID'), ('4', '4 · Confirm')]
SELECTION = frozenset({'user_id'})
INPUTS = SELECTION | {'sign_in_name', 'domain_id', 'caller_id_id'}
STARTED_OVER = 'Something changed while this was open, so setup went back to the start. Nothing was saved.'
WOULD_TAKE_OVER = ('Adding this line would change which service this person calls or texts with today, '
                   'so nothing was changed. Put their services in order on their Connect user first.')
NO_SERVICE = ('This person uses %s today, but Connect has no single service for it that they can use, '
              'so nothing was changed. Give them that service on their Connect user first.')
OTHER_ROLE = ('This person already has VoiceTel as a backup or for texts only, so nothing was changed. '
              'Change that on their Connect user first.')


class VoiceTelPersonOnboarding(models.TransientModel):
    _name = 'connect.voicetel.person.onboarding'
    _description = 'Add a person to VoiceTel'

    user_id = fields.Many2one('res.users', string='Person', ondelete='cascade',
                              help='The person who will call on VoiceTel.')
    sign_in_name = fields.Char(string='Phone sign-in name',
                               help='The name their phone signs in with. Letters and numbers only.')
    domain_id = fields.Many2one(
        'connect.voicetel.domain', string='Phone address', ondelete='cascade',
        default=lambda self: self.env['connect.voicetel.domain'].search([], limit=1),
        help='The address their phone signs in to. It comes from your VoiceTel account.')
    caller_id_id = fields.Many2one(
        'connect.voicetel.outgoing_callerid', string='Caller ID', ondelete='cascade',
        help='The number people see when this person calls. Leave it empty to use your default number.')
    step = fields.Selection(STEPS, default='1', required=True, readonly=True,
                            help='Where this setup has got to. Only the server moves it.')
    finished = fields.Boolean(readonly=True, help='Whether this person has been added.')
    evidence = fields.Json(default=lambda self: {}, readonly=True, help='What each step found.')
    binding = fields.Char(readonly=True, help='A fingerprint of what the steps were done against.')
    notice = fields.Char(readonly=True, help='Why setup went back to the start, if it did.')
    summary = fields.Text(compute='_compute_summary', string='So far', help='What each step found, in words.')

    def _actor(self):
        return deck_actor(self, 'add a person to VoiceTel')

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
        result = super().write(vals)
        for record in self:
            record._authorize()
            if set(vals) & SELECTION:
                record._rewind('1')
        return result

    @api.depends('evidence')
    def _compute_summary(self):
        for record in self:
            record.summary = '\n'.join(
                '%s: %s' % (label, (record.evidence or {}).get(step, {}).get('note', 'not done yet'))
                for step, label in STEPS)

    def _store(self, vals):
        return super(VoiceTelPersonOnboarding, self).write(vals)

    def _existing(self):
        if not self.user_id:
            return self.env['connect.user']
        return self.env['connect.user'].sudo().with_context(active_test=False).search(
            [('user', '=', self.user_id.id)], limit=1)

    def _fingerprint(self):
        existing = self._existing()
        data = [self.user_id.id, self.user_id.active, existing.id,
                existing.originate_provider or '', existing.message_provider or '',
                existing.voicetel_username or '', bool(existing.voicetel_sid),
                [(row.tool_id.id, row.role, row.use, row.sequence)
                 for row in existing.tool_assignment_ids.sorted('id')]]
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

    def _record(self, step, note):
        evidence = dict(self.evidence or {})
        evidence[step] = {'note': note, 'time': fields.Datetime.to_string(fields.Datetime.now())}
        self._store({'evidence': evidence, 'binding': self._fingerprint(), 'notice': False})

    def _open(self):
        return {'type': 'ir.actions.act_window', 'name': 'Add a person', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'views': [(False, 'form')], 'target': 'new'}

    # What each step checks. Finishing runs all three again.
    def _tool(self):
        companies = self.user_id.company_ids.ids
        tools = self.env['connect.tool'].sudo().search(
            [('adapter', '=', 'voicetel'), '|', ('company_id', '=', False), ('company_id', 'in', companies)], limit=2)
        if not tools:
            raise UserError('VoiceTel is not set up for this person\'s company yet. Run Set up VoiceTel first.')
        if len(tools) > 1:
            raise UserError('There is more than one VoiceTel phone system for this person\'s company. Keep one first.')
        return tools

    def _check_person(self):
        user = self.user_id
        if not user:
            raise UserError('Choose a person.')
        if not user.active or user.share:
            raise UserError('That person cannot use Connect, because their user is archived or is not internal.')
        if not user.has_group('connect.group_user'):
            raise UserError('That person does not have Connect access yet. Give it to them first.')
        if self._existing() and not self._existing().active:
            raise UserError('This person\'s Connect user is archived. Restore it first.')
        return self._tool()

    def _check_phone(self):
        settings = self.env['connect.settings'].sudo()
        if not settings.get_param('voicetel_phone_enabled'):
            raise UserError('The browser phone is turned off for VoiceTel, so this person could not use it. '
                            'Turn it on under More VoiceTel settings first.')
        existing = self._existing()
        name = (self.sign_in_name or '').strip()
        if existing.voicetel_sid and name != existing.voicetel_username:
            raise UserError('This person already signs in as %s, and that cannot be changed here.'
                            % existing.voicetel_username)
        if not re.fullmatch(r'[A-Za-z0-9]+', name):
            raise UserError('Enter a phone sign-in name, using only letters and numbers.')
        if self.env['connect.user'].sudo().with_context(active_test=False).search_count(
                [('voicetel_username', '=', name), ('id', '!=', existing.id)], limit=1):
            raise UserError('Someone else already signs in as %s. Choose another name.' % name)
        if not self.domain_id:
            raise UserError('Connect has no phone address yet. Add one on the VoiceTel menu, then bring your account in.')
        if not existing.voicetel_sid:
            if not self.domain_id.sudo().cred_list_sid:
                raise UserError('This phone address is not ready at VoiceTel yet. Bring your account in first.')
            if not self.env['connect.user']._voicetel_sync_enabled():
                raise UserError('Auto Sync is off for VoiceTel, so Connect cannot create this person\'s phone sign-in. '
                                'Turn it on under More VoiceTel settings, in developer mode, first.')
        return name

    def _check_caller(self):
        if self.caller_id_id:
            row = self.caller_id_id.sudo()
            if row.callerid_type == 'outgoing_callerid' and row.status != 'validated':
                raise UserError('VoiceTel has not validated %s yet, so it cannot be shown as the caller ID. '
                                'Choose another.' % row.number)
            return row.number
        default = self.env['connect.voicetel.outgoing_callerid'].sudo().search(
            [('is_default', '=', True)], limit=1)
        if not default:
            raise UserError('Choose the caller ID. You have no default number to fall back on.')
        return default.number

    # Moving between steps
    def action_continue(self):
        self._authorize(steps=('1', '2', '3'))
        if not self._fresh():
            return self._open()
        if self.step == '1':
            self._check_person()
            existing = self._existing()
            if not self.sign_in_name:
                suggested = existing.voicetel_username or re.sub(r'[^A-Za-z0-9]', '', self.user_id.login)
                self._store({'sign_in_name': suggested})
            if existing.voicetel_outgoing_callerid and not self.caller_id_id:
                self._store({'caller_id_id': existing.voicetel_outgoing_callerid.id})
            self._record('1', '%s.' % self.user_id.name)
        elif self.step == '2':
            self._record('2', 'Their phone signs in as %s.' % self._check_phone())
        else:
            self._record('3', 'Calls from %s.' % self._check_caller())
        self._store({'step': str(int(self.step) + 1), 'notice': False})
        return self._open()

    def action_back(self):
        self._authorize(steps=('2', '3', '4'))
        if self._fresh():
            self._rewind(str(int(self.step) - 1))
        return self._open()

    def action_finish(self):
        self._authorize(steps=('4',))
        if not self._fresh():
            return self._open()
        tool = self._check_person()
        name = self._check_phone()
        number = self._check_caller()
        connect_user = self._connect_user()
        self._assign_line(connect_user, tool)
        changes = {'voicetel_username': name, 'voicetel_domain': self.domain_id.id,
                   'voicetel_sip_enabled': True, 'voicetel_phone_enabled': True,
                   'voicetel_outgoing_callerid': self.caller_id_id.id or connect_user.voicetel_outgoing_callerid.id}
        changes = {key: value for key, value in changes.items()
                   if (connect_user[key].id if hasattr(connect_user[key], 'ids') else connect_user[key]) != value}
        if changes:
            connect_user.write(changes)
        self._record('4', '%s is added. Their phone signs in as %s, and calls show %s.' % (
            self.user_id.name, name, number))
        self._store({'finished': True})
        return self._open()

    def _connect_user(self):
        return self._existing() or self.env['connect.user'].sudo().create({'user': self.user_id.id})

    @api.model
    def _service_for(self, connect_user, adapter):
        """The one live service this person could use for a stored selection, or a refusal."""
        companies = connect_user.user.company_ids.ids
        tools = self.env['connect.tool'].sudo().search(
            [('adapter', '=', adapter), '|', ('company_id', '=', False), ('company_id', 'in', companies)], limit=2)
        if len(tools) != 1:
            labels = dict(connect_user._fields['originate_provider']._description_selection(self.env))
            raise UserError(NO_SERVICE % labels.get(adapter, adapter))
        return tools

    @api.model
    def _assign_line(self, connect_user, tool):
        """Give this person a line on TOOL, leaving what they use today exactly where it is.

        The mirror on assignment rows writes the stored selections from the rows, and clears
        one with no row behind it. So a person with no rows first gets explicit rows for what
        is stored, in the same create as the new one, which goes last. A selection already on
        VoiceTel goes on the new row, since one person has one row per service. If a selection
        they had or the first line they had moved, this refuses, and the whole step rolls back.

        Nothing here writes a stored selection. A person with none has it filled in only when
        this row is their first active voice row, because the mirror does that for every such
        row. They had no provider for it to take over from.
        """
        connect_user, tool = connect_user.sudo(), tool.sudo()
        rows = connect_user.tool_assignment_ids
        own = rows.filtered(lambda row: row.tool_id == tool)
        if own:
            if own.role != 'active' or own.use not in ('voice', 'both'):
                raise UserError(OTHER_ROLE)
            return own
        voice, message = connect_user.originate_provider, connect_user.message_provider
        first_voice, first_message = connect_user.first_tool('voice'), connect_user.first_tool('message')
        new = []
        use = 'voice'
        if not rows:
            if voice and voice != tool.adapter:
                new.append({'tool_id': self._service_for(connect_user, voice).id,
                            'use': 'both' if message == voice else 'voice', 'sequence': 10})
            if message and message not in (voice, tool.adapter):
                new.append({'tool_id': self._service_for(connect_user, message).id, 'use': 'message',
                            'sequence': 10 + 10 * len(new)})
            if message == tool.adapter:
                use = 'both'
        last = max(rows.mapped('sequence') + [row['sequence'] for row in new] + [0])
        new.append({'tool_id': tool.id, 'use': use, 'sequence': last + 10})
        created = self.env['connect.user.tool'].sudo().create(
            [dict(row, user_id=connect_user.id, role='active') for row in new])
        connect_user.invalidate_recordset(['originate_provider', 'message_provider', 'tool_assignment_ids'])
        # An empty voice selection may fill in, by the mirror, as above. A filled one may not move.
        if ((voice and connect_user.originate_provider != voice)
                or connect_user.message_provider != message
                or (first_voice and connect_user.first_tool('voice') != first_voice)
                or (first_message and connect_user.first_tool('message') != first_message)):
            raise UserError(WOULD_TAKE_OVER)
        return created[-1]
