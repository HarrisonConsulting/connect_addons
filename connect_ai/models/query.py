# -*- coding: utf-8 -*-

import ast
import json
import logging
from urllib.parse import urljoin
from odoo import api, fields, models
import openai  # For error types


logger = logging.getLogger(__name__)


class Query(models.Model):
    _name = 'connect.query'
    _description = 'Query'
    _rec_name = 'id'

    prompt = fields.Text(
        help='Question sent to the AI model, together with the data from the chosen sources.')
    sources = fields.Many2many('connect.query_source',
        help='Data sources whose records are sent with the prompt.')
    result = fields.Text(readonly=True, help='Answer returned by the AI model.')
    status = fields.Selection(default='draft', readonly=True, selection=[
        ('draft', 'draft'),
        ('process', 'process'),
        ('done', 'done'),
        ('error', 'error'),
    ], help='Where the query stands: draft, being processed, done or failed.')
    price = fields.Float(default=0, digits=(16, 3), readonly=True,
        help='Cost the AI provider reported for this query.')
    error = fields.Char(readonly=True, help='Why the query failed, when it did.')
    token = fields.Char(help='Reference token stored with the query.')
    query_prompt = fields.Many2one('connect.query_prompt', help='Template the prompt was taken from.')

    def get_ai_client(self):
        """Get OpenAI client from connect.settings (supports custom base_url for LiteLLM)"""
        return self.env['connect.settings'].get_openai_client()

    def submit_query(self):
        self.ensure_one()
        client = self.get_ai_client()
        if not client:
            self.error = 'Missing "openai_api_key"! Check -> Connect/Settings/General/API Keys!'
            return False
        if self.error:
            self.error = False

        settings = self.env['connect.settings']
        api_url = settings.get_param('api_url')
        url = urljoin(api_url, 'ai_query')
        data = {}
        for rule in self.sources:
            domain = ast.literal_eval(rule.domain) if rule.domain else []
            read_fields = [field.name for field in rule.field_ids]
            data.update({rule.model_id.name: self.env[rule.model_id.model].search(domain).read(read_fields)})

        try:
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=[
                    {"role": "system", "content": self.prompt},
                    {"role": "user", "content": json.dumps(data)}
                ]
            )
            self.result = response.choices[0].message.content
        except openai.AuthenticationError as e:
            self.error = "Authentication error: {}".format(e)

    @api.onchange('query_prompt')
    def _on_change_query_prompt(self):
        self.prompt = self.query_prompt.content
