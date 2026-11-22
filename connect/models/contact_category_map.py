# -*- coding: utf-8 -*-
from odoo import api, fields, models

from ..tools.contact_contract import CATEGORIES, DEFAULT_CATEGORY, method_category

# Methods outside connect's dependencies whose sends carry a known category.
# They are wrapped at registry load when their model is installed.
METHOD_CATEGORIES = (
    ('sign.request.item', '_send_sms', 'transactional', 'otp'),
    ('account.followup.report', '_send_sms', 'collections', 'followup'),
    ('hr.referral.send.sms', 'send_sms_referral', 'marketing',
     'recruiting outreach to a candidate the referrer names'),
)


class ContactCategoryMap(models.Model):
    """The contact category of sends made from records of one model."""
    _name = 'connect.contact.category_map'
    _description = 'Contact category mapping'
    _order = 'res_model'

    res_model = fields.Char(required=True, help='Technical name of the model the send is made from.')
    category = fields.Selection(
        [(c, c.replace('_', ' ').capitalize()) for c in CATEGORIES], required=True,
        help='Category given to sends from this model.')
    basis = fields.Char(help='Why the category fits, such as appointment or otp.')

    _model_uniq = models.UniqueIndex('(res_model)', 'A model is mapped once.')

    @api.model
    def _resolve(self, res_model=None, category=None):
        """``(category, source)`` for a send.

        A method hook wins, then the caller's explicit category, then the
        mapping of the record's model, then the default.
        """
        hooked = method_category()
        if hooked:
            return hooked[0], 'mapped'
        if category:
            return category, 'explicit'
        if res_model:
            self.env.cr.execute(
                'SELECT category FROM connect_contact_category_map WHERE res_model = %s', [res_model])
            row = self.env.cr.fetchone()
            if row:
                return row[0], 'mapped'
        return DEFAULT_CATEGORY, 'default'
