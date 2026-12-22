from odoo import models, fields


class Favorite(models.Model):
    _name = 'connect.favorite'
    _order = 'id desc'
    _description = 'Favorite'

    name = fields.Char(help='Name shown for the favourite in the phone.')
    phone_number = fields.Char(required=True, help='Number the favourite dials.')
    user = fields.Many2one('res.users', ondelete='set null', help='User whose phone shows this favourite.')
    partner = fields.Many2one('res.partner', ondelete='set null', help='Contact the favourite belongs to.')
    line_key = fields.Char(
        readonly=True,
        help='The phone line of the call this favorite was starred from. Calling '
             'the favorite uses that line once. Empty means the line selected in '
             'the phone.')
