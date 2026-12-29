# -*- coding: utf-8 -*-
"""The seam between the queue and campaign engines and a carrier.

Core owns the entry points. A carrier implements them by name:
`_carrier_<action>_<provider>` for each action it offers, and the four
required methods `_carrier_<required>_<provider>` that every carrier has.
Features are what a carrier's markup and transport can carry rather than
methods core calls; a carrier lists them in `_carrier_features_<provider>`.
What a carrier can do is read from both and then narrowed by
`_carrier_capabilities_narrow`, the way the softphone seam on connect.channel
works.

Core builds every call program once (connect.queue.admit, _hold_program and
_redirect_program) from the verbs in connect.tools.carrier. A carrier renders
a program, and an action may adapt one, for instance by sending a re-ask to
its own address, but never builds its own copy.
"""

from odoo import api, models
from odoo.exceptions import UserError

# Methods core calls on a carrier, as `_carrier_<action>_<provider>`:
#   hold_loop(task, decision, program, params) -> program
#       the hold program core built for `decision`, adapted to the carrier
#   redirect_leg(task, purpose, program) -> bool
#       moves the caller's leg out of the room onto `program`
#   park_call(slot, leg_ref)
#       moves leg `leg_ref` into room slot.conference_name with the slot's
#       hold program; the softphone ends the parking agent's own leg
#   retrieve_call(slot, connect_user, caller_id) -> leg_ref
#       rings `connect_user` into the room of `slot` and returns the new leg's
#       carrier reference
#   end_leg(leg_ref)
#       ends leg `leg_ref`, ringing or answered
CARRIER_ACTIONS = (
    'hold_loop', 'offer_leg', 'cancel_leg', 'bridge_winner', 'drop_loser',
    'redirect_leg', 'leg_state',
    'supervise_listen', 'supervise_whisper', 'supervise_barge', 'unsupervise',
    'originate_callback', 'campaign_originate',
    'park_call', 'retrieve_call', 'end_leg',
)

# What a carrier's programs and transport carry:
#   park            the Park verb holds a leg in a room
#   gather          the Gather verb collects digits
#   voicemail       the Record verb files a message
#   record_bridge   a bridged call is recorded
#   amd             an originated leg reports human or machine
#   chat            chat and SMS conversations reach the queue
#   campaign_gather a campaign call collects a choice
CARRIER_FEATURES = (
    'park', 'gather', 'voicemail', 'record_bridge', 'amd', 'chat',
    'campaign_gather',
)

CARRIER_CAPABILITIES = CARRIER_ACTIONS + CARRIER_FEATURES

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
        caps = {
            cap: hasattr(self, self._carrier_method(cap, provider))
            for cap in CARRIER_ACTIONS
        }
        features = self._carrier_features(provider)
        caps.update({cap: cap in features for cap in CARRIER_FEATURES})
        return self._carrier_capabilities_narrow(provider, caps)

    @api.model
    def _carrier_features(self, provider):
        """The CARRIER_FEATURES `provider` lists as carried."""
        method = self._carrier_method('features', provider)
        if not provider or not hasattr(self, method):
            return frozenset()
        return frozenset(getattr(self, method)())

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
    def carrier_require(self, capability, provider):
        """Refuse in words when `provider` does not offer `capability`."""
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

    @api.model
    def _carrier_call(self, capability, provider, *args, **kwargs):
        """Run action `capability` on `provider`, refusing in words when it is not offered."""
        if capability in CARRIER_FEATURES:
            raise UserError('%s is a carrier feature, not an action.' % capability)
        self.carrier_require(capability, provider)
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
    def carrier_event(self, provider, params, kind=None):
        """`params` of a `provider` webhook as a CarrierEvent. `kind` names
        the event when the webhook it came in on already says what it is."""
        return self._carrier_required('event', provider, params, kind=kind)

    @api.model
    def carrier_render(self, provider, program):
        return self._carrier_required('render', provider, tuple(program))

    @api.model
    def carrier_agent_targets(self, provider, connect_user):
        return tuple(self._carrier_required('agent_targets', provider, connect_user))
