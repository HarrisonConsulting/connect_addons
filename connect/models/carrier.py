# -*- coding: utf-8 -*-
"""The seam between the queue and campaign engines and a carrier.

Core owns the entry points. A carrier implements them by name:
`_carrier_<capability>_<provider>` for each capability it offers, and the
four required methods `_carrier_<required>_<provider>` that every carrier
has. What a carrier can do is read from the methods it implements and then
narrowed by `_carrier_capabilities_narrow`, the way the softphone seam on
connect.channel works.
"""

from odoo import api, models
from odoo.exceptions import UserError

CARRIER_CAPABILITIES = (
    'park', 'hold_loop', 'offer_leg', 'cancel_leg', 'bridge_winner',
    'drop_loser', 'redirect_leg', 'leg_state',
    'supervise_listen', 'supervise_whisper', 'supervise_barge', 'unsupervise',
    'record_bridge', 'gather', 'voicemail', 'originate_callback', 'amd', 'chat',
    'campaign_originate', 'campaign_gather',
)

# Every carrier has these, so they are not capabilities:
#   verify(httprequest) -> bool, refusing when in doubt
#   event(params) -> CarrierEvent
#   render(program) -> (body, mimetype)
#   agent_targets(connect_user) -> tuple of endpoints the agent answers on
CARRIER_REQUIRED = ('verify', 'event', 'render', 'agent_targets')


class ConnectCarrier(models.AbstractModel):
    _name = 'connect.carrier'
    _description = 'Connect carrier seam'

    @api.model
    def _carrier_method(self, name, provider):
        return '_carrier_{}_{}'.format(name, provider)

    @api.model
    def carrier_capabilities(self, provider):
        """What `provider` offers the queue and campaign engines, as {capability: bool}."""
        return self._carrier_capabilities_narrow(provider, {
            cap: hasattr(self, self._carrier_method(cap, provider))
            for cap in CARRIER_CAPABILITIES
        })

    @api.model
    def _carrier_capabilities_narrow(self, provider, caps):
        """Override to turn off what `provider` implements but must not offer yet."""
        return caps

    @api.model
    def carrier_providers(self):
        """The providers that implement every required carrier method."""
        adapters = self.env['connect.tool']._fields['adapter'].get_values(self.env)
        return [
            provider for provider in adapters
            if all(hasattr(self, self._carrier_method(name, provider))
                   for name in CARRIER_REQUIRED)
        ]

    @api.model
    def _carrier_call(self, capability, provider, *args, **kwargs):
        """Run `capability` on `provider`, refusing in words when it is not offered."""
        if capability not in CARRIER_CAPABILITIES:
            raise UserError('Unknown carrier capability: %s.' % capability)
        if not provider:
            raise UserError('Missing telephony provider.')
        if not self.carrier_capabilities(provider).get(capability):
            raise UserError(
                'The %(provider)s carrier does not offer %(capability)s.' % {
                    'provider': provider,
                    'capability': capability.replace('_', ' '),
                })
        return getattr(self, self._carrier_method(capability, provider))(*args, **kwargs)

    @api.model
    def _carrier_required(self, name, provider, *args, **kwargs):
        if not provider:
            raise UserError('Missing telephony provider.')
        method = self._carrier_method(name, provider)
        if not hasattr(self, method):
            raise UserError(
                'The %s carrier cannot carry queues or campaigns.' % provider)
        return getattr(self, method)(*args, **kwargs)

    @api.model
    def carrier_verify(self, provider, httprequest):
        return bool(self._carrier_required('verify', provider, httprequest))

    @api.model
    def carrier_event(self, provider, params):
        return self._carrier_required('event', provider, params)

    @api.model
    def carrier_render(self, provider, program):
        return self._carrier_required('render', provider, tuple(program))

    @api.model
    def carrier_agent_targets(self, provider, connect_user):
        return tuple(self._carrier_required('agent_targets', provider, connect_user))
