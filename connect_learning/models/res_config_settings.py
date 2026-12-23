# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import AccessError

PARAMS = {
    'connect_learning_card_model': ('card_model', True),
    'connect_learning_train_on_own_data': ('train_on_own_data', False),
    'connect_learning_auto_promote': ('auto_promote', False),
}


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    connect_learning_card_model = fields.Boolean(
        string='Learned card detector',
        help='Use the card classifier in use on top of the rule detector. It only adds redactions.')
    connect_learning_train_on_own_data = fields.Boolean(
        string='Learn from our own calls',
        help="When on, this database's own transcripts become training examples. Examples are "
             'kept as word shapes, never card numbers or text. Training happens inside this '
             'database and nothing leaves it. Turn it on only with the consent of the data owner.')
    connect_learning_auto_promote = fields.Boolean(
        string='Use new versions automatically',
        help='Put a newly trained classifier in use when it passes the gate, without waiting '
             'for a learning manager.')
    connect_learning_min_test_spans = fields.Integer(
        string='Minimum test spans', default=100,
        help='Card spans the test set must hold before a version can be put in use.')
    connect_learning_precision_floor = fields.Float(
        string='Precision floor', default=0.9, digits=(3, 3),
        help='Smallest share of flagged words that must be card data, for the rules and a '
             'version together. Masked text cannot be restored.')

    @api.model
    def get_values(self):
        values = super().get_values()
        Model = self.env['connect.learning.model']
        for name, (key, default) in PARAMS.items():
            values[name] = Model._flag(key, default)
        values['connect_learning_min_test_spans'] = int(Model._setting('min_test_spans', 100))
        values['connect_learning_precision_floor'] = float(Model._setting('precision_floor', 0.9))
        return values

    def set_values(self):
        super().set_values()
        Model = self.env['connect.learning.model']
        consented = Model._flag('train_on_own_data')
        if self.connect_learning_train_on_own_data != consented and not self.env.is_admin():
            raise AccessError(_('Only an administrator can change consent to learn from own calls.'))
        params = self.env['ir.config_parameter'].sudo()
        for name, (key, _default) in PARAMS.items():
            params.set_param('connect_learning.%s' % key, str(bool(self[name])))
        params.set_param('connect_learning.min_test_spans', str(self.connect_learning_min_test_spans))
        params.set_param('connect_learning.precision_floor', str(self.connect_learning_precision_floor))
        if self.connect_learning_train_on_own_data != consented:
            self.env['connect.learning.example'].sudo().with_context(active_test=False).search(
                [('origin', '!=', 'synthetic')]
            ).write({'active': self.connect_learning_train_on_own_data})

    def action_connect_learning_purge(self):
        self.env['connect.learning.model']._check_manager()
        self.env['connect.learning.example'].sudo().with_context(active_test=False).search(
            [('origin', '!=', 'synthetic')]).unlink()
        return True
