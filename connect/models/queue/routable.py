# -*- coding: utf-8 -*-

from odoo import fields, models


class QueueRoutable(models.AbstractModel):
    """A carrier's number or extension that can send its callers to a queue.

    The carrier's model inherits this, adds ``('queue', 'Queue')`` to its
    destination selection, and in its own call routing hands a caller bound
    for the queue to `_route_to_queue`.
    """
    _name = 'connect.queue.routable'
    _description = 'Routable to a queue'

    queue = fields.Many2one(
        'connect.queue', ondelete='set null',
        help='The queue callers to this destination wait in.')

    def write(self, vals):
        if 'destination' in vals and vals['destination'] != 'queue':
            vals = dict(vals, queue=None)
        return super().write(vals)

    def _route_to_queue(self, provider, event):
        """The program that admits the caller of `event` to this destination's queue."""
        self.ensure_one()
        return self.queue.admit(provider, event)
