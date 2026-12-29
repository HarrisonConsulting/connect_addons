# -*- coding: utf-8 -*-
"""A concurrent write met inside a carrier callback reaches Odoo, which replays the request."""
import ast
import inspect
import re
from pathlib import Path
from unittest.mock import patch

from psycopg2.errors import SerializationFailure

from odoo.tests import TransactionCase, tagged

ADDONS = Path(__file__).resolve().parents[2]
# Methods a carrier callback runs, and what they call in the same file.
HOOK = re.compile(
    r'(on_\w+|process_call_event|process_channel_event|_on_voicemail_arrival|register_call\w*'
    r'|register_summary_to_rec|_assign_originate_origin|_match_call_records|_notify_thread'
    r'|_process_cdr_locked|_record_intake)$')
BROAD = {'Exception', 'BaseException', 'OperationalError', 'DatabaseError', 'Error'}
GUARD = 'reraise_if_concurrency_retry'
# A handler that must not replay says why: "# Not replayed: <reason>".
REASON = re.compile(r'# Not replayed: \w+')


def _caught(handler):
    if handler.type is None:
        return {'BaseException'}
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {getattr(node, 'attr', getattr(node, 'id', '')) for node in types}


def _lets_through(handler, lines):
    return (GUARD in ast.unparse(handler.body[0])
            or any(isinstance(step, ast.Raise) for step in handler.body)
            or any(REASON.search(line) for line in lines[handler.lineno:handler.body[0].end_lineno]))


def swallowed(source):
    """``(line, method)`` of every handler in SOURCE that hides a conflict from a callback."""
    methods = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef):
            methods.setdefault(node.name, []).append(node)
    names = [name for name in methods if HOOK.match(name)]
    for name in names:
        for node in (node for method in methods[name] for node in ast.walk(method)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in methods and node.func.attr not in names:
                    names.append(node.func.attr)
    lines = source.splitlines()
    return sorted({
        (node.lineno, name) for name in names for method in methods[name] for node in ast.walk(method)
        if isinstance(node, ast.ExceptHandler) and _caught(node) & BROAD and not _lets_through(node, lines)})


@tagged('post_install', '-at_install')
class TestCallbackConflicts(TransactionCase):

    def test_no_call_hook_hides_a_concurrent_write(self):
        files = set(ADDONS.glob('connect*/models/**/*.py'))
        for name in ('connect.call', 'connect.channel', 'connect.recording'):
            files |= {Path(inspect.getfile(cls)) for cls in type(self.env[name])._model_classes__
                      if getattr(cls, '_name', None) == name}
        found = [
            '%s:%s %s' % (path, line, method)
            for path in sorted(files) for line, method in swallowed(path.read_text())]
        self.assertFalse(found, 'These handlers keep Odoo from replaying the callback. Call %s first.' % GUARD)

    def test_the_check_sees_a_hidden_conflict(self):
        source = """
def on_call_status(self):
    try:
        self._assign()
    except Exception%s
        %s
def _assign(self):
    try:
        pass
    except ValueError:
        pass
"""
        self.assertEqual(swallowed(source % (':', 'log()')), [(5, 'on_call_status')])
        self.assertFalse(swallowed(source % (' as error:', GUARD + '(error)')))
        self.assertFalse(swallowed(source % (':', '# Not replayed: a call was placed.\n        log()')))

    def test_a_revocation_that_meets_a_concurrent_write_is_replayed(self):
        Revocation = type(self.env['connect.contact.revocation'])
        with patch.object(Revocation, '_commitment_key', return_value='key'), \
                patch.object(Revocation, '_append', side_effect=SerializationFailure()), \
                self.assertRaises(SerializationFailure):
            self.env['connect.contact.revocation']._record_intake(
                self.env.company, 'test', 'message-1', '+15550100', '+15550101', 'sms', 'STOP')
