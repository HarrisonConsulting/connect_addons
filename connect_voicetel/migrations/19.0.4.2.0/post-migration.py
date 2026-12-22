"""Give each person with a VoiceTel SIP setup a VoiceTel line on the core panel.

The VoiceTel panel used to load from the SIP setup alone. The core panel loads from
assignment rows, so without a row this person would lose VoiceTel from the panel.

This adds rows and writes nothing else: no existing row, no stored selection, no
callflow. A person whose stored selections a row would change gets no row, and the
log says why. Running it again finds the row and does nothing.

The mirror on assignment rows is skipped, and its answer worked out here. A provider
module that loads after this one has no selection value yet, so the mirror would
clear that provider's stored selection.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


class _Refused(Exception):
    """Why this person keeps what they have and gets no VoiceTel line."""


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    people = env['connect.user'].with_context(active_test=False).search([
        ('voicetel_sip_enabled', '=', True),
        ('voicetel_username', '!=', False),
        ('voicetel_domain', '!=', False),
    ], order='id')
    if not people:
        return
    tools = env['connect.tool'].with_context(active_test=False).search([], order='id')
    if not tools.filtered(lambda tool: tool.adapter == 'voicetel'):
        # No company: a database has one VoiceTel account, shared by all its companies.
        tools |= env['connect.tool'].create({'name': 'VoiceTel', 'adapter': 'voicetel', 'company_id': False})
        _logger.info('Created the VoiceTel tool')
    known = {field: _selection_values(env, field) for field in ('originate_provider', 'message_provider')}
    added = refused = 0
    for person in people:
        if person.tool_assignment_ids.filtered(lambda row: row.tool_id.adapter == 'voicetel'):
            continue
        try:
            with cr.savepoint():
                _add_line(env, person, tools.filtered('active'), known)
            added += 1
        except _Refused as reason:
            refused += 1
            person.invalidate_recordset()
            _logger.warning('connect.user %s gets no VoiceTel line: %s', person.id, reason)
    _logger.info('VoiceTel lines: %s added, %s refused', added, refused)


def _selection_values(env, field):
    """Every value of this selection, including those of modules that have not loaded yet."""
    env.cr.execute(
        """
        SELECT s.value
          FROM ir_model_fields_selection s
          JOIN ir_model_fields f ON f.id = s.field_id
         WHERE f.model = 'connect.user' AND f.name = %s
        """,
        (field,),
    )
    return {row[0] for row in env.cr.fetchall()} | set(env['connect.user']._fields[field].get_values(env))


def _service(person, tools, adapter):
    """The one live tool this person can use for ADAPTER, or a refusal."""
    companies = person.user.company_ids
    found = tools.filtered(lambda tool: tool.adapter == adapter and (
        not tool.company_id or tool.company_id in companies))
    if not found:
        raise _Refused('no live %s tool for their company' % adapter)
    return found


def _add_line(env, person, tools, known):
    """Rows for what is stored, if it has none, then the VoiceTel row. All or nothing."""
    rows = person.tool_assignment_ids
    voice, message = person.originate_provider, person.message_provider
    first_voice, first_message = person.first_tool('voice'), person.first_tool('message')
    line = _service(person, tools, 'voicetel')[:1]
    voice_unbacked = voice and voice != 'voicetel' and not rows.filtered(lambda row: row.use in ('voice', 'both'))
    message_unbacked = message and not rows.filtered(lambda row: row.use in ('message', 'both'))
    new = []
    if voice_unbacked and message_unbacked and message == voice:
        new.append((voice, 'both'))
    else:
        if voice_unbacked:
            new.append((voice, 'voice'))
        if message_unbacked and message != 'voicetel':
            new.append((message, 'message'))
    sequence = max(rows.mapped('sequence') + [0])
    vals = []
    for adapter, use in new:
        tool = _service(person, tools, adapter)
        if len(tool) > 1:
            raise _Refused('more than one %s tool for their company' % adapter)
        if tool in rows.tool_id:
            raise _Refused('stored %s has no row for %s, and its row on that tool is not rewritten' % (use, adapter))
        sequence += 10
        vals.append({'tool_id': tool.id, 'use': use, 'sequence': sequence})
    vals.append({
        'tool_id': line.id,
        'use': 'both' if message_unbacked and message == 'voicetel' else 'voice',
        'sequence': sequence + 10,
    })
    env['connect.user.tool'].with_context(connect_skip_provider_mirror=True).create(
        [dict(row, user_id=person.id, role='active') for row in vals])
    person.invalidate_recordset(['tool_assignment_ids'])

    mirrored = {use: person.ordered_tools(use).filtered(lambda row: row.role == 'active')[:1].tool_id.adapter
                for use in ('voice', 'message')}
    voice_after = mirrored['voice'] if mirrored['voice'] in known['originate_provider'] else False
    message_after = mirrored['message'] if mirrored['message'] in known['message_provider'] else False
    if (voice_after or False) != (voice or False):
        raise _Refused('it would change their voice provider from %s to %s' % (voice, voice_after))
    if (message_after or False) != (message or False):
        raise _Refused('it would change their message provider from %s to %s' % (message, message_after))
    if (first_voice and person.first_tool('voice') != first_voice) or (
            first_message and person.first_tool('message') != first_message):
        raise _Refused('it would go ahead of their first row')
