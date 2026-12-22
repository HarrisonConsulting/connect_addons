# -*- coding: utf-8 -*-
"""Shared fixture helpers for the connect_enqueue suite."""


def set_capacity(env, agent, channel='voice', max_concurrent=1):
    """Give ``agent`` exactly one capacity row for ``channel``.

    ``connect.agent.create`` seeds a voice row so the ``missing_capacity``
    health invariant never fires on a fresh agent, and
    ``(agent_id, channel)`` is unique — so a fixture that wants a specific
    concurrency writes the seeded row rather than adding a second one.
    """
    Capacity = env['connect.agent.channel.capacity']
    existing = agent.channel_capacity_ids.filtered(
        lambda c: c.channel == channel)
    if existing:
        existing.write({'max_concurrent': max_concurrent})
        return existing
    return Capacity.create({
        'agent_id': agent.id,
        'channel': channel,
        'max_concurrent': max_concurrent,
    })
