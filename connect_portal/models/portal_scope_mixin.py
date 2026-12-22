# -*- coding: utf-8 -*-
"""Reusable portal data-scoping mixin.

Holds the ``_portal_base_domain()`` + ``sudo()``-then-scope pattern in one
place. The portal access gate (the controller) decides *who* gets in; this mixin enforces
*which rows* they may see, so a portal jsonrpc handler never calls a bare
``search([])`` that would leak the global pool.

A model that serves portal data multi-inherits this mixin and overrides
``_portal_base_domain``::

    class ConnectCall(models.Model):
        _name = 'connect.call'
        _inherit = ['connect.call', 'portal.scope.mixin']

        @api.model
        def _portal_base_domain(self):
            return [('voicemail_box_id.member_ids', 'in', [self.env.user.id])]

Like ``portal_base.py``, this is connect-agnostic and extractable later.
"""

from odoo import api, models


class PortalScopeMixin(models.AbstractModel):
    _name = 'portal.scope.mixin'
    _description = 'Portal Data-Scoping Helper'

    @api.model
    def _portal_base_domain(self):
        """Domain limiting records to those the current portal user may see.

        Fails closed: the default denies everything. Every consumer model
        overrides this with its own ownership domain.
        """
        return [('id', '=', 0)]

    @api.model
    def _portal_scoped_search(self, extra_domain=None, **kwargs):
        """``search`` confined to ``_portal_base_domain()``.

        Sudoed because portal users typically lack direct ACL access to the
        underlying model; the controller gate plus this domain are the
        authorization boundary.
        """
        domain = self._portal_base_domain() + (extra_domain or [])
        return self.sudo().search(domain, **kwargs)

    @api.model
    def _portal_scoped_count(self, extra_domain=None):
        domain = self._portal_base_domain() + (extra_domain or [])
        return self.sudo().search_count(domain)

    @api.model
    def _portal_scoped_get(self, res_id):
        """Fetch one in-scope record, or an empty recordset.

        Returns empty rather than raising so callers never leak the existence
        of out-of-scope records.
        """
        record = self.sudo().search(
            self._portal_base_domain() + [('id', '=', res_id)], limit=1)
        return record
