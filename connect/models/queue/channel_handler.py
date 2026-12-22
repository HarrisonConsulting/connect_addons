# -*- coding: utf-8 -*-
"""connect.channel.handler — AbstractModel base for per-channel runtimes.

The dispatcher's `_dial_agent_for_reservation` resolves the per-channel
handler via `env['connect.channel.handler.<channel>']` and delegates the
six lifecycle / supervisor primitives. The base raises NotImplementedError
on every method so an under-implemented subclass is loudly broken.

Channel isolation invariant I13: handler resolution + every method
invocation in the dispatcher MUST be wrapped in `try/except` so a chat
outage does not block voice dispatch. See dispatcher.py
`_dispatch_via_handler` for the wrapper.

Precedent for AbstractModel-of-AbstractModels delegation:
  /mnt/odoo/19.0/odoo/addons/payment/models/payment_provider.py — provider
  hierarchy where each acquirer (`payment_stripe`, `payment_paypal`)
  inherits a base AbstractModel and overrides primitive methods.
"""

import logging

from odoo import models

_logger = logging.getLogger(__name__)


class ConnectChannelHandler(models.AbstractModel):
    """Abstract base for per-channel runtime handlers.

    Concrete subclasses live in `channel_voice.py`, `channel_chat.py`,
    `channel_sms.py`, `channel_email.py`. Each `_inherit`s this model
    and `_name`s itself `connect.channel.handler.<channel>` to match the
    dispatcher resolution `env[f'connect.channel.handler.{channel}']`.
    """

    _name = 'connect.channel.handler'
    _inherit = 'connect.work.provider'
    _description = 'Channel Handler (abstract base)'

    # ------------------------------------------------------------------
    # Reservation lifecycle
    # ------------------------------------------------------------------

    def offer(self, reservation):
        """Initiate the channel-specific offer (e.g. dial / participant.create).

        Returns truthy on success; falsy when offer was not placed (handler
        will not retry; the reservation is left for the dispatcher's
        timeout reconciler).
        """
        raise NotImplementedError(
            'connect.channel.handler.offer must be overridden')

    def accept(self, reservation):
        """Channel-specific accept transition; called by webhook controllers.

        Mirrors `connect.task.reservation._accept` — most channels have
        their own webhook contract that maps `reservation_id` (or task
        identifiers) to a `_accept()` call. This shim exists so non-voice
        channels can record their own pre-accept hooks.
        """
        raise NotImplementedError(
            'connect.channel.handler.accept must be overridden')

    def close(self, reservation, outcome):
        """Channel-specific close — release carrier conversation participant /
        mark mail.thread done / etc. Outcome string follows the
        `connect.task.reservation.outcome` Selection.
        """
        raise NotImplementedError(
            'connect.channel.handler.close must be overridden')

    # ------------------------------------------------------------------
    # Supervisor primitives
    # ------------------------------------------------------------------

    def monitor(self, task, supervisor):
        """Silent monitor — supervisor observes without being visible."""
        raise NotImplementedError(
            'connect.channel.handler.monitor must be overridden')

    def coach(self, task, supervisor):
        """Whisper coach — supervisor speaks/messages only the agent."""
        raise NotImplementedError(
            'connect.channel.handler.coach must be overridden')

    def barge(self, task, supervisor):
        """Full barge — supervisor visible to customer + agent."""
        raise NotImplementedError(
            'connect.channel.handler.barge must be overridden')

    # ------------------------------------------------------------------
    # Health.event recorder shared by all channels.
    # ------------------------------------------------------------------

    def _record_channel_error(self, task=None, reservation=None, details=''):
        """Persist a `channel_error` health.event row.

        Wires the channel handler error path to the `channel_error_rate`
        invariant in models/health.py. The invariant counts these rows
        in the last minute and warns above an operator-configurable
        threshold; without this writer the threshold is dead — the
        existing channel-handler logs at WARNING/ERROR, but no health
        row is created.
        """
        try:
            details_text = (details or '')[:200]
            self.env['connect.dispatcher.health.event'].sudo().create({
                'check_name': 'channel_error',
                'severity': 'warning',
                'details': (
                    f'Channel {self._name} error: {details_text}'),
                # task_id intentionally omitted — health.event has no
                # task FK by design (cross-domain triage row).
            })
        except Exception:
            _logger.exception(
                '[channel] event=health_event_record_failed handler=%s '
                'task_id=%s reservation_id=%s',
                self._name,
                task.id if task else None,
                reservation.id if reservation else None)
