"""Run the rules over records and keep their verdicts as findings.

evaluate() upserts one finding per (rule code, record). A finding whose rule
now passes becomes resolved. A warning a manager accepted stays accepted only
while its message is unchanged.
"""
import html
import re
from collections import namedtuple

from odoo import fields

from ..tools import public_fetch
from . import rules

Page = namedtuple('Page', ['url', 'status', 'html', 'text', 'error', 'ok'])

_SCRIPT_RE = re.compile(r'(?is)<(script|style)\b.*?</\1>')
_TAG_RE = re.compile(r'(?s)<[^>]+>')


def html_to_text(markup):
    """The visible text of an HTML page, whitespace collapsed."""
    text = _SCRIPT_RE.sub(' ', markup or '')
    text = html.unescape(_TAG_RE.sub(' ', text))
    return re.sub(r'\s+', ' ', text).strip()


class Context:
    """What a check may ask for: pages, the evaluation mode and Textable's reply setting."""

    def __init__(self, env, strict=False):
        self.env = env
        self.strict = strict
        self._pages = {}

    def page(self, url):
        if url not in self._pages:
            fetched = public_fetch.fetch(url)
            self._pages[url] = Page(
                fetched.url or url, fetched.status, fetched.text, html_to_text(fetched.text),
                fetched.error, fetched.status == 200 and not fetched.error)
        return self._pages[url]

    def keyword_replies_enabled(self):
        if 'connect.sms.policy' not in self.env:
            return False
        policy = self.env['connect.sms.policy'].sudo()
        if 'keyword_replies' not in policy._fields:
            return False
        return bool(policy.search_count([('keyword_replies', '=', True)]))


def _flatten(records):
    if hasattr(records, '_name'):
        return list(records)
    flat = []
    for item in records:
        flat.extend(_flatten(item))
    return flat


def evaluate(records, strict=False):
    """Evaluate a recordset or a list of recordsets; return the findings of every rule that ran."""
    records = [r for r in _flatten(records) if r._name in rules.APPLIES_TO]
    if not records:
        return None
    env = records[0].env
    ctx = Context(env, strict=strict)
    Finding = env['connect.provisioning.finding'].sudo()
    now = fields.Datetime.now()
    result = Finding
    for record in records:
        kinds = rules.APPLIES_TO[record._name]
        for rule in rules.RULES:
            if rule.applies_to not in kinds:
                continue
            result |= Finding._sync(rule, record, rule.check(ctx, record), now)
    return result
