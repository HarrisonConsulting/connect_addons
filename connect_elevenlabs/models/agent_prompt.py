# -*- coding: utf-8 -*-
from odoo import models, fields


class ElevenlabsAgentPrompt(models.Model):
    _name = 'connect.elevenlabs_agent_prompt'
    _description = 'Elevenlabs Agent Prompt Version'
    _order = 'id desc'

    name = fields.Char(required=True, help='Name the prompt version is listed under.')
    agent = fields.Many2one('connect.elevenlabs_agent', required=True, ondelete='cascade',
        help='Agent this prompt version belongs to.')
    prompt = fields.Text(required=True, help='Instructions the agent follows in conversation.')
