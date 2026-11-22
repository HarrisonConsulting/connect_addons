# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..tools.contact_contract import ENFORCED_BY_DEFAULT, STAGES, enforcement_change, enforcement_change_open

_logger = logging.getLogger(__name__)

# (registry id, company id, class) already warned about a missing row.
_WARNED = set()


class ContactEnforcement(models.Model):
    """Whether one deny class refuses contact for one company, or observes it."""
    _name = 'connect.contact.enforcement'
    _description = 'Contact enforcement'
    _order = 'company_id, deny_class'

    company_id = fields.Many2one(
        'res.company', required=True, ondelete='cascade', index=True,
        help='Company the state applies to.')
    deny_class = fields.Selection(
        [(s, s.replace('_', ' ').capitalize()) for s in STAGES], required=True,
        help='Class of refusal codes the state applies to.')
    state = fields.Selection(
        [('observe', 'Observe'), ('enforce', 'Enforce')], required=True, default='observe',
        help='Observe records what would be refused and lets the contact go ahead. '
             'Enforce refuses it.')

    _class_uniq = models.UniqueIndex('(company_id, deny_class)', 'One state per company and class.')

    @api.model
    def _default_state(self, deny_class):
        return 'enforce' if deny_class in ENFORCED_BY_DEFAULT else 'observe'

    @api.model
    def _state(self, company_id, deny_class):
        """The class's state for the company. With no row, the default."""
        self.env.cr.execute(
            "SELECT state FROM connect_contact_enforcement WHERE company_id = %s AND deny_class = %s",
            [company_id, deny_class])
        row = self.env.cr.fetchone()
        if row:
            return row[0]
        key = (id(self.env.registry), company_id, deny_class)
        if key not in _WARNED:
            _WARNED.add(key)
            _logger.warning(
                'Company %s has no contact enforcement row for %s; using %s.',
                company_id, deny_class, self._default_state(deny_class))
        return self._default_state(deny_class)

    @api.model
    def _ensure_rows(self, companies):
        existing = {
            (row.company_id.id, row.deny_class)
            for row in self.sudo().search([('company_id', 'in', companies.ids)])
        }
        missing = [
            {'company_id': company.id, 'deny_class': cls, 'state': self._default_state(cls)}
            for company in companies for cls in STAGES
            if (company.id, cls) not in existing
        ]
        if missing:
            with enforcement_change():
                self.sudo().create(missing)

    @api.model_create_multi
    def create(self, vals_list):
        if not enforcement_change_open():
            raise UserError('Contact enforcement rows are created with the company.')
        return super().create(vals_list)

    def write(self, vals):
        if 'state' in vals and not enforcement_change_open():
            raise UserError('Use Enforce or Observe to change a contact enforcement state.')
        return super().write(vals)

    def _set_state(self, state):
        for row in self:
            if row.state == state:
                continue
            before = row.state
            with enforcement_change():
                row.sudo().write({'state': state})
            self.env['connect.contact.gate']._record_enforcement_change(row, before, state)
        return True

    def action_enforce(self):
        self.check_access('write')
        return self._set_state('enforce')

    def action_observe(self):
        self.check_access('write')
        return self._set_state('observe')
