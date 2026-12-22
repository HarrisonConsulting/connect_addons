# -*- coding: utf-8 -*-
"""Give every existing activity the glyph its name asks for.

`icon` was a hand-typed field almost nobody filled, and it has just become the
thing the softphone, the systray badge and the minimised dialer all draw. It is
now computed from the activity's name, but a stored compute only runs for rows
whose column is being created — this column already exists, so an upgraded site
would keep its NULLs and render an activity bar full of blanks.

Only empty icons are touched: a site that typed its own glyph chose it, and the
compute is `readonly=False` precisely so that choice survives.
"""

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    blank = env['connect.agent.activity'].with_context(active_test=False).search(
        [('icon', 'in', (False, ''))])
    for activity in blank:
        activity.icon = activity._infer_icon()
