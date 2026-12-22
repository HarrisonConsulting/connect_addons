from datetime import datetime, timedelta
from odoo import models, fields, api


class Debug(models.Model):
    _name = 'connect.debug'
    _description = 'Connect Debug'
    _order = 'id desc'
    _rec_name = 'id'

    model = fields.Char(help='Model the debug entry was written for.')
    message = fields.Text(help='Debug output recorded for troubleshooting.')

    @api.model
    def vacuum(self, hours=24):
        expire_date = datetime.utcnow() - timedelta(hours=hours)
        records = self.env['connect.debug'].search([
            ('create_date', '<=', expire_date.strftime('%Y-%m-%d %H:%M:%S'))
        ])
        records.unlink()
