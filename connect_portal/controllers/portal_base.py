# -*- coding: utf-8 -*-
"""Reusable portal-framework controller base.

Generalizes the access-gate pattern proven in a dealer portal
(``_require_portal_access`` + ``res.users._can_access_dealers_portal``) into a
small, portal-agnostic base so every portal module gates the same way instead
of copy-pasting a decorator.

A portal controller subclasses ``PortalOwlController``, names the
``res.users`` predicate that decides access, and decorates each route with
``@portal_route_guard``::

    class ConnectPortal(PortalOwlController):
        _portal_access_method = '_can_access_connect_portal'

        @http.route('/connect-portal/console', type='http', auth='user', website=True)
        @portal_route_guard
        def console(self, **kw):
            return self._render_portal_page('connect_portal.console_page')

This module is currently shipped inside ``connect_portal``; it is written
free of any connect-specific knowledge so it can be extracted into a standalone
portal-framework module once a second consumer needs it.
"""

from functools import wraps

from odoo import http
from odoo.exceptions import AccessError
from odoo.http import request


def portal_route_guard(func):
    """Enforce ``self._check_portal_access()`` before a route runs.

    URLs are guessable, so hiding a menu link is never sufficient; the gate is
    enforced server-side on every route.
    """
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        self._check_portal_access()
        return func(self, *args, **kwargs)
    return wrapper


class PortalOwlController(http.Controller):
    """Base for portal controllers that mount OWL components on website pages."""

    # Subclasses set this to the name of the ``res.users`` predicate method
    # that returns True when the current user may use the portal.
    _portal_access_method = None

    def _check_portal_access(self):
        """Raise ``AccessError`` unless the current user passes the gate."""
        if not self._portal_access_method:
            raise AccessError("Portal access method not configured.")
        checker = getattr(request.env.user, self._portal_access_method, None)
        if not (checker and checker()):
            raise AccessError("You do not have access to this portal.")

    def _render_portal_page(self, template, values=None):
        """Render a website page that mounts an OWL component.

        The CSRF token is available to templates via ``request.csrf_token()``;
        the full-bleed ``website.layout`` wrapping lives in the template.
        """
        return request.render(template, dict(values or {}))
