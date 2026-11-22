# -*- coding: utf-8 -*-
from odoo import api, fields, models

KINDS_COVERED = ('internal', 'redirect', 'non_contact', 'excluded')
KINDS_GATEABLE = ('wrapper', 'gated_client', 'dial_guard', 'intake', 'unowned')


class ContactEgress(models.Model):
    """One place where contact can leave the database."""
    _name = 'connect.contact.egress'
    _description = 'Contact egress site'
    _order = 'module, site'

    module = fields.Char(required=True, help='Module that holds the site; the row loads whether or not it is installed.')
    site = fields.Char(required=True, help='Dotted path and qualified function name of the site.')
    kind = fields.Selection([
        ('wrapper', 'Wrapper'),
        ('gated_client', 'Gated carrier client'),
        ('dial_guard', 'Dial guard'),
        ('intake', 'Inbound intake'),
        ('internal', 'Internal destination'),
        ('redirect', 'Redirect, no new destination'),
        ('non_contact', 'No contact'),
        ('excluded', 'Excluded'),
        ('unowned', 'Unowned'),
    ], required=True, help='How contact at this site is, or is not, gated.')
    origin_key = fields.Char(index=True, help='Origin whose contact leaves here.')
    owner_slice = fields.Char(help='Work slice that owns the gate for this site.')
    exclusion_reason = fields.Text(help='Why the gate cannot reach this site. Required for an excluded row.')
    gate_ids = fields.One2many(
        'connect.contact.egress_gate', 'egress_id',
        help='Gate implementations shipped by installed modules.')
    gated = fields.Boolean(
        compute='_compute_gated', store=True,
        help='An installed module ships a gate row for this site.')

    _site_uniq = models.UniqueIndex('(module, site)', 'A site is registered once.')
    _excluded_reason = models.Constraint(
        "CHECK(kind != 'excluded' OR exclusion_reason IS NOT NULL)",
        'An excluded egress site needs its reason.')

    @api.depends('gate_ids')
    def _compute_gated(self):
        for row in self:
            row.gated = bool(row.gate_ids)

    @api.model
    def _installed_modules(self):
        return set(self.env['ir.module.module'].sudo().search(
            [('state', 'in', ('installed', 'to upgrade'))]).mapped('name'))

    @api.model
    def _gated_client_origins(self):
        """Origins whose carrier client is gated in this database."""
        installed = self._installed_modules()
        rows = self.sudo().search([('kind', '=', 'gated_client'), ('gated', '=', True)])
        return {r.origin_key for r in rows if r.module in installed and r.origin_key}

    @api.model
    def _census_ungated(self):
        """Installed rows that need a gate and have none."""
        installed = self._installed_modules()
        rows = self.sudo().search([('kind', 'in', KINDS_GATEABLE), ('gated', '=', False)])
        return rows.filtered(lambda r: r.module in installed)


class ContactEgressGate(models.Model):
    """A gate implementation at one egress site, shipped by its module."""
    _name = 'connect.contact.egress_gate'
    _description = 'Contact egress gate'

    egress_id = fields.Many2one(
        'connect.contact.egress', required=True, ondelete='cascade', index=True,
        help='Site this gate covers.')
    module = fields.Char(required=True, help='Module that implements the gate.')
    kind = fields.Selection([
        ('wrapper', 'Wrapper'),
        ('gated_client', 'Gated carrier client'),
        ('dial_guard', 'Dial guard'),
        ('intake', 'Inbound intake'),
    ], required=True, help='How the gate reaches the site.')
    test_ref = fields.Char(required=True, help='module.tests.file:Class.test_method that proves the gate.')
