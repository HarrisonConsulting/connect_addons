# -*- coding: utf-8 -*-
"""Backend wizard to provision an external portal agent end to end.

An internal admin picks a partner, chooses queues / skills / capacity, and the
wizard creates (or reuses) a share=True portal user, grants the portal-agent
group, builds the telephony identity (connect.user) and the agent
(connect.agent, is_portal=True), wires queue / skill / capacity rows and
voicemail-box membership, and sends the portal sign-in invite. The new user
never gains ``base.group_user`` — it stays a seat-free portal user.
"""

import re

from odoo import Command, api, fields, models
from odoo.exceptions import UserError


class ConnectPortalAgentInvite(models.TransientModel):
    _name = 'connect.portal.agent.invite'
    _description = 'Invite Portal Agent'

    partner_id = fields.Many2one(
        'res.partner', string='Contact', required=True,
        help='The person to provision as an external portal agent. A portal '
             'user is created for (or reused from) this contact.')
    email = fields.Char(
        string='Login Email', required=True,
        help='Login and invitation address for the portal user.')
    domain_id = fields.Many2one(
        'connect.twilio.domain', string='Telephony Domain', required=True,
        default=lambda self: self._default_domain(),
        help='SIP/telephony domain the agent identity is created under.')
    username = fields.Char(
        required=True,
        help='PBX username for the telephony identity (alphanumeric).')
    queue_ids = fields.Many2many(
        'connect.queue', string='Queues',
        help='Queues this agent is assigned to receive work from.')
    skill_ids = fields.Many2many(
        'connect.skill', string='Skills',
        help='Skills granted to the agent for skill-based routing.')
    team_id = fields.Many2one(
        'connect.team', string='Team',
        help='Optional team membership for supervision and scoping.')
    cap_voice = fields.Integer(
        string='Voice Capacity', default=1,
        help='Max concurrent voice tasks. 0 disables voice for this agent.')
    cap_chat = fields.Integer(
        string='Chat Capacity', default=0,
        help='Max concurrent chat tasks. 0 disables chat.')
    cap_email = fields.Integer(
        string='Email Capacity', default=0,
        help='Max concurrent email tasks. 0 disables email.')
    cap_sms = fields.Integer(
        string='SMS Capacity', default=0,
        help='Max concurrent SMS tasks. 0 disables SMS.')
    create_voicemail_box = fields.Boolean(
        string='Personal Voicemail Box', default=True,
        help='Ensure the agent is a member of their personal voicemail box.')

    @api.model
    def _default_domain(self):
        return self.env['connect.twilio.domain'].search(
            [('subdomain', 'not like', 'byoc')], limit=1)

    @api.model
    def _suggest_username(self, partner):
        """Derive a unique alphanumeric PBX username from the contact."""
        base = (partner.email or partner.name or 'agent').split('@')[0]
        clean = re.sub(r'[^A-Za-z0-9]', '', base) or 'agent'
        candidate, n = clean, 1
        ConnectUser = self.env['connect.user'].sudo()
        while ConnectUser.search_count([('username', '=', candidate)]):
            n += 1
            candidate = f'{clean}{n}'
        return candidate

    @api.onchange('partner_id')
    def _onchange_partner_id(self):
        if self.partner_id:
            self.email = self.partner_id.email or ''
            self.username = self._suggest_username(self.partner_id)

    # ------------------------------------------------------------------
    def action_invite(self):
        self.ensure_one()
        partner = self.partner_id
        login = (self.email or '').strip().lower()
        if not login:
            raise UserError(self.env._('A login email is required to invite a portal agent.'))
        if not self.domain_id:
            raise UserError(self.env._('A telephony domain is required.'))

        user = self._get_or_create_portal_user(partner, login)

        # Telephony identity. connect.user.create auto-creates a voicemail box
        # and grants the portal group via the manage_group branch (share user).
        # No explicit group write here — that would be a second code path and
        # could place a non-share user in the portal group.
        cuser = self.env['connect.user'].sudo().create({
            'username': self.username,
            'domain': self.domain_id.id,
            'user': user.id,
            'client_enabled': True,
        })

        agent = self.env['connect.agent'].sudo().create({
            'connect_user_id': cuser.id,
            'is_portal': True,
        })
        if self.team_id:
            agent.team_ids = [Command.link(self.team_id.id)]

        self._assign_queues(agent)
        self._assign_skills(agent)
        self._apply_capacities(agent)

        if self.create_voicemail_box and cuser.voicemail_box_id:
            cuser.voicemail_box_id.sudo().write(
                {'member_ids': [Command.link(user.id)]})

        self._send_portal_invite(user)

        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('Portal Agent'),
            'res_model': 'connect.agent',
            'res_id': agent.id,
            'view_mode': 'form',
            'target': 'current',
        }

    # ------------------------------------------------------------------
    def _get_or_create_portal_user(self, partner, login):
        """Return a portal (share) user for the contact, creating one if needed.

        A freshly created user is portal-only (group_portal): it never gains
        ``base.group_user`` and so consumes no internal seat. We refuse to turn
        an existing *internal* user into a portal agent — that would either
        burn a seat or grant backend access — so the seat-free invariant holds.
        """
        user = partner.user_ids[:1]
        if user:
            if not user.sudo().share:
                raise UserError(self.env._(
                    'Contact "%s" already has an internal user. Provision a '
                    'portal agent from a contact without an internal login.',
                    partner.name))
            return user.sudo()
        return self.env['res.users'].sudo().with_context(no_reset_password=True).create({
            'name': partner.name,
            'login': login,
            'email': login,
            'partner_id': partner.id,
            'company_id': self.env.company.id,
            'company_ids': [Command.set(self.env.company.ids)],
            'group_ids': [Command.set([self.env.ref('base.group_portal').id])],
        })

    def _assign_queues(self, agent):
        AgentQueue = self.env['connect.agent.queue'].sudo()
        for queue in self.queue_ids:
            AgentQueue.create({'agent_id': agent.id, 'queue_id': queue.id})

    def _assign_skills(self, agent):
        AgentSkill = self.env['connect.agent.skill'].sudo()
        for skill in self.skill_ids:
            AgentSkill.create({'agent_id': agent.id, 'skill_id': skill.id})

    def _apply_capacities(self, agent):
        """Set per-channel capacity from the wizard. connect.agent.create
        seeds voice=1; reconcile every channel to the chosen value."""
        Cap = self.env['connect.agent.channel.capacity'].sudo()
        wanted = {
            'voice': self.cap_voice,
            'chat': self.cap_chat,
            'email': self.cap_email,
            'sms': self.cap_sms,
        }
        for channel, maxc in wanted.items():
            existing = agent.channel_capacity_ids.filtered(
                lambda c: c.channel == channel)
            if maxc and maxc > 0:
                if existing:
                    existing.max_concurrent = maxc
                else:
                    Cap.create({'agent_id': agent.id, 'channel': channel,
                                'max_concurrent': maxc})
            elif existing:
                existing.unlink()

    def _send_portal_invite(self, user):
        """Send the portal sign-in invitation (auth_signup set-password mail)."""
        user.sudo().partner_id.signup_prepare()
        template = self.env.ref(
            'auth_signup.portal_set_password_email', raise_if_not_found=False)
        if template:
            template.with_context(
                dbname=self.env.cr.dbname, lang=user.sudo().lang,
            ).send_mail(user.id, force_send=False)
