# -*- coding: utf-8 -*-
"""connect.agent.activity — admin-extensible activity catalog.

Activity records are data, not hardcoded enum values. Category drives
dispatcher eligibility (via `can_be_assigned`). Default catalog
is seeded via data/activity_defaults.xml.
"""

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

# Keyword -> FontAwesome glyph. An activity catalog is site-authored free text
# ("Coffee Break", "Team Huddle", "Wrap Up"), so the glyph is read out of the
# name rather than asked for: an admin who names a status gets an icon that
# already matches it. First match wins, which is why the narrower phrase is
# listed before the word it contains -- "not ready" before "ready", "after
# call" before "call".
_NAME_ICONS = (
    (('not ready', 'unavailable', 'away'), 'fa-minus-circle'),
    (('after call', 'wrap', 'acw', 'disposition'), 'fa-pencil-square-o'),
    (('lunch', 'meal', 'dinner'), 'fa-cutlery'),
    (('break', 'coffee', 'rest'), 'fa-coffee'),
    (('restroom', 'personal', 'comfort'), 'fa-user'),
    (('train', 'course', 'learn', 'onboard'), 'fa-graduation-cap'),
    (('meeting', 'huddle', 'standup', 'stand-up', '1:1'), 'fa-calendar'),
    (('coach', 'mentor'), 'fa-comments-o'),
    (('monitor', 'listen', 'observe'), 'fa-headphones'),
    (('barge', 'whisper'), 'fa-bullhorn'),
    (('consult', 'transfer'), 'fa-user-plus'),
    (('ring',), 'fa-bell'),
    (('reserv', 'offer', 'pending'), 'fa-hourglass-half'),
    (('talk', 'call', 'outbound', 'inbound', 'dial'), 'fa-phone'),
    (('email', 'mail'), 'fa-envelope-o'),
    (('chat', 'message', 'sms'), 'fa-comment-o'),
    (('ticket', 'case', 'admin', 'paperwork', 'project'), 'fa-file-text-o'),
    (('ready', 'available', 'idle'), 'fa-check-circle'),
    (('offline', 'logged out', 'log out', 'sign out'), 'fa-power-off'),
    (('busy', 'do not disturb', 'dnd', 'blocked'), 'fa-ban'),
)

# The floor under the keyword pass: every category has a glyph, so a status
# named in a language the table does not speak still renders as something.
_CATEGORY_ICONS = {
    'available': 'fa-check-circle',
    'unavailable': 'fa-minus-circle',
    'busy': 'fa-phone',
    'transitory': 'fa-hourglass-half',
    'offline': 'fa-power-off',
}


class ConnectAgentActivity(models.Model):
    _name = 'connect.agent.activity'
    _description = 'Connect Agent Activity Definition'
    _order = 'sequence, id'

    name = fields.Char(required=True, translate=True)
    active = fields.Boolean(
        default=True,
        help='Archived activities stay available to the state machine (it '
             'resolves them by XML id) but disappear from the agent status '
             'picker. This is how a site trims the seeded catalog down to '
             'the handful of statuses it actually uses.',
    )
    sequence = fields.Integer(
        default=10,
        help='Determines the priority order of this activity type within admin screens and softphone agent status dropdowns.',
    )
    category = fields.Selection([
        ('available', 'Available'),
        ('unavailable', 'Unavailable'),
        ('busy', 'Busy (on a call / ACW / consult / coaching)'),
        ('transitory', 'Transitory (Reserved / Ringing)'),
        ('offline', 'Offline'),
    ], required=True,
       help='The core dispatcher classification. Maps states to the legacy presence_status and DND tables for downstream routing engines.',
    )
    can_be_assigned = fields.Boolean(
        compute='_compute_can_be_assigned', store=True,
        help='Indicates whether agents in this state are eligible to receive task and call dispatches from the automatic call distributor (ACD).',
    )
    requires_reason = fields.Boolean(
        default=False,
        help='Requires the agent to select a valid reason or disposition code when transitioning into this state (e.g., specific breaks or wrap-up work).',
    )
    reason_ids = fields.One2many(
        'connect.agent.activity.reason', 'activity_id',
        help='The list of valid reason/disposition codes configured for this specific agent activity.',
    )

    timeout_seconds = fields.Integer(
        default=0,
        help='The duration limit in seconds before the agent automatically transitions to the next designated activity state.',
    )
    next_activity_id = fields.Many2one(
        'connect.agent.activity',
        help='The destination activity status when the active state timeout duration is exceeded.',
    )

    color = fields.Integer(
        default=0,
        help='Odoo kanban color index used to visually represent this status in softphones and agent dashboards.',
    )
    icon = fields.Char(
        compute='_compute_icon', store=True, readonly=False,
        help='FontAwesome class (e.g. "fa-coffee") drawn beside the status '
             'everywhere it is shown: the softphone activity bar, the systray '
             'phone badge and the minimised dialer. Read from the name so a '
             'new status arrives already wearing a glyph -- type your own to '
             'override it, and note that renaming the status infers a fresh '
             'one over the top.',
    )
    is_system = fields.Boolean(
        default=False,
        help='Flags system-level statuses (e.g., Offline, On Call) that are seeded by default and cannot be deleted.',
    )
    is_machine_state = fields.Boolean(
        default=False,
        help='This status is set automatically by the dispatcher, a carrier '
             'webhook, or a supervisor action. The code resolves it by XML '
             'id, and the softphone reads its category, colour and timeout '
             'to render whatever status the agent is currently in — so it '
             'must always exist and stay usable. Machine states cannot be '
             'archived.',
    )
    agent_selectable = fields.Boolean(
        default=True,
        help='Show this status in the softphone picker so an agent can '
             'choose it. Turn off for statuses only the system should set: '
             'picking Talking or Barged by hand means nothing and desyncs '
             'the agent from the call it is supposed to be on.',
    )

    @api.depends('name', 'category')
    def _compute_icon(self):
        for rec in self:
            rec.icon = rec._infer_icon()

    def _infer_icon(self):
        """The glyph this status's own words ask for, category as the floor."""
        self.ensure_one()
        haystack = (self.name or '').lower()
        for keywords, icon in _NAME_ICONS:
            if any(keyword in haystack for keyword in keywords):
                return icon
        return _CATEGORY_ICONS.get(self.category, 'fa-circle-o')

    @api.depends('category')
    def _compute_can_be_assigned(self):
        for rec in self:
            rec.can_be_assigned = rec.category == 'available'

    @api.constrains('category')
    def _check_category_known(self):
        """Reject categories that connect.agent._PRESENCE_MAP cannot
        translate to a legacy (presence_status, dnd_enabled) tuple.

        Without this guard, an admin could create an activity with a
        typoed category, drive an agent into it, and the dual-write would
        silently fall back to ('offline', False) — making the agent
        invisible to dispatch with no obvious symptom. Constraining at
        catalog creation time surfaces the typo immediately."""
        valid = set(self.env['connect.agent']._PRESENCE_MAP.keys())
        for rec in self:
            if rec.category and rec.category not in valid:
                raise ValidationError(_(
                    "Activity category %(cat)r is unknown. Allowed: %(valid)s.",
                    cat=rec.category, valid=sorted(valid),
                ))

    @api.constrains('active')
    def _check_archive_allowed(self):
        """A status the system drives must always be there to be driven into.

        Archiving is how a site trims the seed catalog down to the statuses it
        actually uses, and that is safe for anything an agent merely picks by
        hand. It is NOT safe for a machine state. The state machine resolves
        those by XML id and browses by id, which ignores `active`, so the
        transition itself would still fire — but the softphone builds its
        catalog from a plain search() and then looks the agent's CURRENT
        status up inside it. Archive a machine state and the widget stops
        resolving the agent's own status: category, colour and timeout all go
        blank, and the ACW wrap-up countdown (which keys off
        timeout_seconds + category) silently stops working.

        Driven off is_machine_state rather than a hardcoded XML id list, so a
        site that adds its own automated status gets the same protection.
        """
        for rec in self:
            if not rec.active and rec.is_machine_state:
                raise ValidationError(_(
                    "Activity '%(name)s' cannot be archived: it is set "
                    "automatically by the system, and the softphone reads it "
                    "to display whatever status an agent is currently in. "
                    "To keep it out of the agent's status picker, untick "
                    "'Agent Selectable' instead of archiving it.",
                    name=rec.name,
                ))

    def unlink(self):
        # Guard system-seeded activities from accidental deletion.
        for rec in self:
            if rec.is_system:
                from odoo.exceptions import UserError
                raise UserError(_(
                    "Activity '%(name)s' is system-seeded and cannot be "
                    "deleted. Archive related agents instead.",
                    name=rec.name,
                ))
        return super().unlink()


class ConnectAgentActivityReason(models.Model):
    _name = 'connect.agent.activity.reason'
    _description = 'Activity Reason Code'
    _order = 'activity_id, code'

    activity_id = fields.Many2one(
        'connect.agent.activity', required=True, ondelete='cascade',
        help='Activity this reason belongs to. ACW dispositions, '
             'Not-Ready reasons, Consult reasons all point to their parent.',
    )
    code = fields.Char(
        required=True,
        help='Machine code, e.g. "resolved", "callback_scheduled".',
    )
    name = fields.Char(required=True, translate=True)
    paid = fields.Boolean(
        default=True,
        help='Whether time in this reason counts as paid work for '
             'utilization/adherence reporting.',
    )
