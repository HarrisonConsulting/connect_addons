from odoo import api, fields, models
from odoo.exceptions import ValidationError
from ..tools import dial_policy, words
from ..tools.route import Stage

# Every person in a group is a call leg, and every step can be a wait for the caller.
MAX_GROUP = 8
MAX_STEPS = 8
STAYS_ON_ITS_APPLICATION = 'A callflow stays on its application. Make a new one for another application.'


class Callflow(models.Model):
    _name = 'connect.apidaze.callflow'
    _description = 'What an incoming call to a number on one APIdaze application does, step by step'
    _order = 'name, id'

    name = fields.Char(required=True, help='A name for this callflow, for your own use.')
    config_id = fields.Many2one(
        'connect.apidaze.config', string='Application', required=True, index=True, ondelete='restrict',
        help='The application this callflow belongs to. Only numbers on it can use it, because a '
             'number stays with its carrier and its application.')
    company_id = fields.Many2one(
        related='config_id.company_id', store=True, index=True,
        help='The company of the application. Only this company sees the callflow.')
    step_ids = fields.One2many(
        'connect.apidaze.callflow.step', 'callflow_id', string='Steps',
        help='What happens to a call, in order. A step that cannot ring anyone when the call reaches '
             'it is passed by. When no step is left, the call ends.')
    number_ids = fields.One2many(
        'connect.apidaze.number', 'callflow_id', string='Numbers', readonly=True,
        help='The numbers using this callflow. Choose a callflow on the number.')
    def write(self, values):
        if 'config_id' in values and any(rec.config_id.id != values['config_id'] for rec in self):
            raise ValidationError(STAYS_ON_ITS_APPLICATION)
        return super().write(values)

    @api.ondelete(at_uninstall=False)
    def _unlink_unused(self):
        if self.sudo().number_ids:
            raise ValidationError('A number is using this callflow. Choose something else on the number first.')


class CallflowStep(models.Model):
    _name = 'connect.apidaze.callflow.step'
    _description = 'One step of an APIdaze callflow: ring a person, ring a group, or forward'
    _order = 'sequence, id'
    _rec_name = 'kind'

    callflow_id = fields.Many2one(
        'connect.apidaze.callflow', required=True, index=True, ondelete='cascade',
        help='The callflow this step belongs to.')
    company_id = fields.Many2one(
        related='callflow_id.company_id', store=True, index=True,
        help='The company of the application. Only this company sees the step.')
    sequence = fields.Integer(default=10, help='Steps run in this order.')
    kind = fields.Selection(
        [('person', 'Ring a person'), ('group', 'Ring a group'), ('forward', 'Forward to a number'),
         ('voicemail', 'Leave a message')],
        string='Step', required=True, default='person',
        help='Ring a person or a group rings their approved SIP phones, or their browser seats, on this application. Forward rings '
             'a number outside Connect, which can cost money. Leave a message asks the caller to record '
             'one, and the recording is kept with the call.')
    user_id = fields.Many2one(
        'res.users', string='Person', ondelete='set null',
        help='The person to ring. They need this line, and one approved SIP phone or browser seat on this application.')
    user_ids = fields.Many2many(
        'res.users', 'connect_apidaze_callflow_step_user_rel', 'step_id', 'user_id', string='Group',
        help='The people to ring at the same time. Anyone who cannot take a call now is left out.')
    forward_to = fields.Char(
        string='Forward to',
        help='The whole number to ring, like +13125550123. The same rules apply as for a number you '
             'dial on this line, and each forward counts toward the calls per application per day.')
    ring_seconds = fields.Integer(
        string='Ring for (seconds)', default=0,
        help="How long this step rings before the next one. 0 uses the application's ring limit, "
             'and a step never rings longer than that limit.')
    trouble = fields.Char(
        string='Can it ring now?', compute='_compute_trouble',
        help='What is stopping this step from ringing right now, in words. Empty when nothing is.')

    @api.depends('kind', 'user_id', 'user_ids', 'forward_to', 'callflow_id.config_id')
    def _compute_trouble(self):
        for rec in self:
            step = rec.sudo()
            config = step.callflow_id.config_id
            if not config:
                rec.trouble = False
            elif step.kind == 'forward':
                rec.trouble = step.forward_to and config._forward_refusal(step.forward_to)
            elif step.kind == 'voicemail':
                rec.trouble = False
            else:
                people = step.user_id if step.kind == 'person' else step.user_ids
                seats = [config._ringable_phone(user) for user in people]
                ringing = any(seat and step.env['connect.apidaze.number']._rings_now(seat) for seat in seats)
                rec.trouble = False if ringing else (
                    'Nobody here can take a call now. A person needs this line and one approved SIP phone or browser seat on this application.')

    @api.constrains('kind', 'user_id', 'user_ids', 'forward_to', 'ring_seconds', 'callflow_id')
    def _check_step(self):
        for rec in self.sudo():
            config = rec.callflow_id.config_id
            people = rec.env['res.users']
            if rec.kind == 'person':
                if not rec.user_id:
                    raise ValidationError('Choose the person this step rings.')
                people = rec.user_id
            elif rec.kind == 'group':
                if not rec.user_ids:
                    raise ValidationError('Choose the people this step rings.')
                if len(rec.user_ids) > MAX_GROUP:
                    raise ValidationError('A group can ring at most %d people.' % MAX_GROUP)
                people = rec.user_ids
            elif rec.kind == 'voicemail':
                pass
            else:
                words = dial_policy.refusal(rec.forward_to or '', config.destination_scope, config._line_numbers())
                if words:
                    raise ValidationError(words)
            if any(config.company_id not in user.company_ids for user in people):
                raise ValidationError('A callflow can ring only people in its company.')
            if rec.ring_seconds < 0:
                raise ValidationError('A step cannot ring for less than no time. Use 0 for the ring limit.')
            if len(rec.callflow_id.step_ids) > MAX_STEPS:
                raise ValidationError('A callflow can have at most %d steps.' % MAX_STEPS)

    @api.model_create_multi
    def create(self, vals_list):
        steps = super().create(vals_list)
        steps.sudo().callflow_id.number_ids._store_route()
        return steps

    def write(self, values):
        flows = self.sudo().callflow_id
        result = super().write(values)
        (flows | self.sudo().callflow_id).number_ids._store_route()
        return result

    def unlink(self):
        flows = self.sudo().callflow_id
        result = super().unlink()
        flows.exists().number_ids._store_route()
        return result

    def _stage(self, number):
        """This step as it can ring now, for a call to NUMBER. Every rule is read again each time."""
        self.ensure_one()
        step = self.sudo()
        config = number.config_id
        if step.kind == 'voicemail':
            return Stage(ring=step.ring_seconds, voicemail=True)
        if step.kind == 'forward':
            if not step.forward_to or config._forward_refusal(step.forward_to):
                return Stage()
            return Stage((step.forward_to,), ring=step.ring_seconds, forward=step.forward_to)
        people = step.user_id if step.kind == 'person' else step.user_ids
        pairs = [(user, number._ringable_phone(user)) for user in people.sorted('id')]
        return number._seat_stage([(user, seat) for user, seat in pairs if seat], step.ring_seconds)
