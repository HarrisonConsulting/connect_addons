# -*- coding: utf-8 -*-

import logging
import re
from urllib.parse import urljoin
from odoo import fields, models, api, release
from odoo.exceptions import ValidationError
from odoo.addons.connect.models.settings import debug

logger = logging.getLogger(__name__)


class OutgoingRule(models.Model):
    _name = "connect.outgoing_rule"
    _description = "Outgoing Rule"
    _order = "pattern"

    name = fields.Char(required=True, help='Name the outgoing rule is listed under.')
    byoc = fields.Many2one("connect.byoc", string="BYOC", ondelete="cascade",
        help='Trunk calls matching this rule leave through.')
    pattern = fields.Char(required=True, help='Pattern a dialled number must match to use this rule.')
    is_enabled = fields.Boolean(string="Enabled", default=True, help='Whether the rule is applied.')
    add_prefix = fields.Char(
        string="Add Prefix",
        help="Prefix to add to the beginning of the phone number before dialing"
    )
    trim_leading_digits = fields.Integer(
        string="Trim Leading Digits",
        help="Number of digits to remove from the beginning of the phone number before dialing"
    )

    @api.model
    def find_rule(self, number):
        rules = {}
        for rule in self.sudo().search([("is_enabled", "=", True)]):
            if re.match(r"^\{}".format(rule.pattern), number):
                rules[rule.pattern] = rule.id
        # Get the deepest match.
        if rules:
            keys = list(rules.keys())
            keys.sort()
            last_rule = keys[-1]
            debug(
                self, "Found rule ID {} pattern {}.".format(rules[last_rule], last_rule)
            )
            return self.browse(rules[last_rule])
        else:
            logger.error("No rules found for number %s", number)

    def _byoc_dial_number(self, number):
        self.ensure_one()
        if self.trim_leading_digits and self.trim_leading_digits > 0:
            number = number[self.trim_leading_digits:]
        if self.add_prefix:
            number = self.add_prefix + number
        return number

    @api.constrains("pattern")
    def check_pattern(self):
        return
        for rec in self:
            if rec.pattern and not rec.pattern.startswith("+"):
                raise ValidationError("Pattern must start with +")
