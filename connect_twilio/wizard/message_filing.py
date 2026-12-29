from odoo import api, fields, models


class MessageFiling(models.TransientModel):
    _name = 'connect.twilio.message.filing'
    _description = 'File a Twilio text on a record'

    message_id = fields.Many2one('connect.message', 'Text', required=True, readonly=True, ondelete='cascade',
        help='The received text to file.')
    record = fields.Reference(selection='_records', help='The contact or document the text belongs to.')

    @api.model
    def _records(self):
        models = self.env['ir.model'].sudo().search([('is_mail_thread', '=', True), ('transient', '=', False)])
        return [(row.model, row.name) for row in models
                if row.model in self.env and self.env[row.model]._auto and self.env[row.model].has_access('write')]

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        if 'record' in fields_list and not values.get('record'):
            message = self.env['connect.message'].browse(values.get('message_id'))
            partner = self.env['res.partner'].get_partner_by_number(message.from_number) if message else False
            if partner:
                values['record'] = 'res.partner,%s' % partner.id
        return values

    def action_file(self):
        self.ensure_one()
        self.message_id._twilio_file(self.record)
        return {'type': 'ir.actions.act_window_close'}
