# -*- coding: utf-8 -*-
"""How each carrier answers the carrier contract, read from the source.

The addons are read as text: no Odoo, no database, no network, and no module
is imported except the contract table itself. The conformance tests and
`scripts/carrier_matrix.py` both use this reader, so there is one set of rules.
"""

import ast
import re
import runpy
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = 'connect/tools/carrier_contract.py'
ANSWERS = 'carrier_answers.py'
STEP_METHOD = re.compile(r'_(carrier|softphone)_(\w+)_([a-z0-9]+)$')
TRANSPORT = re.compile(r'telephony_transports["\']\)\s*\.add\(\s*["\'](\w+)["\']')
STEP_MODEL = {'carrier': 'connect.carrier', 'softphone': 'connect.channel'}
QUEUE_KINDS = ('required', 'action', 'feature')
# Longest reason a reader gets, and how alike two carriers' code is before
# the matrix says so.
REASON_LIMIT = 220
ALIKE = 0.6


class Function(NamedTuple):
    module: str
    path: str
    owner: str
    name: str
    node: ast.AST
    words: frozenset
    is_route: bool
    klass: ast.AST


class Cell(NamedTuple):
    """What one carrier does about one step. `state` is one of the contract's
    STATES, or `works`, or `proof` when the code is there and a live call has
    still to open it."""
    state: str
    why: str = ''
    size: str = ''
    lines: int = 0


class Problem(NamedTuple):
    rule: str
    provider: str
    where: str
    text: str


class Carrier:
    def __init__(self, provider, module, path):
        self.provider, self.module, self.path = provider, module, path
        self.label = provider
        self.answers, self.queues = {}, None
        self.methods, self.features, self.proven = {}, frozenset(), None
        self.has_transport = False


def _strings(node):
    return {n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _words(node):
    words = _strings(node)
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute):
            words.add(n.attr)
        elif isinstance(n, ast.Name):
            words.add(n.id)
    return frozenset(words)


def _is_docstring(node):
    return (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str))


def _body(node):
    return node.body[1:] if node.body and _is_docstring(node.body[0]) else node.body


def _owner(klass):
    """The Odoo model a class extends, else the class's own name."""
    found = {}
    for item in klass.body:
        if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name):
            found[item.targets[0].id] = item.value
    for key in ('_name', '_inherit'):
        value = found.get(key)
        if isinstance(value, ast.Constant):
            return value.value
        if isinstance(value, ast.List) and len(value.elts) == 1:
            return value.elts[0].value
    return klass.name


def _is_route(node):
    names = (getattr(d.func if isinstance(d, ast.Call) else d, 'attr', None)
             or getattr(d.func if isinstance(d, ast.Call) else d, 'id', None)
             for d in node.decorator_list)
    return 'route' in names


def _pattern(text, hole):
    return re.compile('.+'.join(re.escape(part) for part in re.split(hole, text)) + r'\Z')


class Source:
    def __init__(self, root):
        self.root = Path(root)
        self.contract = runpy.run_path(str(self.root / CONTRACT))
        self.steps = self.contract['STEPS']
        self.by_name = self.contract['BY_NAME']
        self.depends, self.functions, self.carriers = {}, [], {}
        self.faults, self.compares = [], []
        self._proven, self._transports = {}, set()
        self._called, self._called_like = set(), []
        for manifest in sorted(self.root.glob('*/__manifest__.py')):
            self.depends[manifest.parent.name] = set(
                ast.literal_eval(manifest.read_text(encoding='utf-8')).get('depends', ()))
        for module in self.depends:
            self._read_answers(module)
        for module in self.depends:
            self._read_module(module)
        self._collect()

    # ---- reading -------------------------------------------------------
    def _fault(self, rule, provider, where, text):
        self.faults.append(Problem(rule, provider, where, text))

    def _read_answers(self, module):
        path = self.root / module / ANSWERS
        if not path.exists():
            return
        where = '%s/%s' % (module, ANSWERS)
        found = {}
        for node in ast.parse(path.read_text(encoding='utf-8')).body:
            if _is_docstring(node):
                continue
            try:
                name = node.targets[0].id
                if isinstance(node.value, ast.Dict):
                    keys = [ast.literal_eval(key) for key in node.value.keys]
                    for key in sorted({key for key in keys if keys.count(key) > 1}):
                        self._fault('twice', module, where, '%s is answered twice.' % key)
                found[name] = ast.literal_eval(node.value)
            except (AttributeError, ValueError, TypeError):
                self._fault('not-plain', module, where,
                            'Line %d is not a plain value.' % node.lineno)
        provider = found.get('PROVIDER')
        if not provider:
            self._fault('not-plain', module, where, 'PROVIDER is missing.')
            return
        carrier = self.carriers[provider] = Carrier(provider, module, where)
        carrier.label = found.get('LABEL') or provider
        carrier.answers = found.get('ANSWERS') or {}
        carrier.queues = found.get('QUEUES')

    def _files(self, module, *suffixes):
        base = self.root / module
        for path in sorted(base.rglob('*')):
            parts = path.relative_to(base).parts
            if (path.suffix in suffixes and path.is_file()
                    and not {'tests', 'checks', 'migrations', 'lib', 'node_modules'} & set(parts)
                    and not any(part.startswith('.') for part in parts)):
                yield path, '%s/%s' % (module, '/'.join(parts))

    def _read_module(self, module):
        for path, where in self._files(module, '.py'):
            if where == CONTRACT:
                continue
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in tree.body:
                if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                    self._read_proven(node)
                functions = [(node, node.name, None)] if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)) else [
                    (item, _owner(node), node)
                    for item in (node.body if isinstance(node, ast.ClassDef) else ())
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))]
                for item, owner, klass in functions:
                    self.functions.append(Function(
                        module, where, owner, item.name, item, _words(item),
                        _is_route(item), klass))
            for node in ast.walk(tree):
                if isinstance(node, ast.Compare):
                    named = _strings(node) & set(self.carriers)
                    if named:
                        self.compares.append((module, where, node.lineno, named))
        for path, where in self._files(module, '.js', '.xml'):
            text = path.read_text(encoding='utf-8')
            if path.suffix == '.js':
                self._transports.update(TRANSPORT.findall(text))
                for found in re.finditer(r'[!=]==?\s*["\'](\w+)["\']', text):
                    if found.group(1) in self.carriers:
                        self.compares.append((module, where, text.count('\n', 0, found.start()) + 1,
                                              {found.group(1)}))
            if path.suffix == '.js' or 'static' in path.parts:
                self._called.update(re.findall(r'["\'`](\w+)["\'`]', text))
                self._called_like += [
                    _pattern(found, r'\$\{[^}]*\}')
                    for found in re.findall(r'`(\w*\$\{[^`]*\}\w+|\w+\$\{[^`]*\}\w*)`', text)]
            else:
                self._called.update(re.findall(
                    r'<(?:button|function|a)\b[^>]*?\bname="(\w+)"', text, re.S))
                for code in re.findall(r'<field name="code"[^>]*>(.*?)</field>', text, re.S):
                    self._called.update(re.findall(r'\w+', code))

    def _read_proven(self, node):
        name = node.targets[0].id
        if name.endswith('_PROVEN'):
            value = node.value.args[0] if isinstance(node.value, ast.Call) else node.value
            self._proven[name] = frozenset(ast.literal_eval(value))

    def _collect(self):
        for function in self.functions:
            match = STEP_METHOD.match(function.name)
            if not match:
                continue
            seam, name, provider = match.groups()
            carrier = self.carriers.get(provider)
            where = '%s:%d' % (function.path, function.node.lineno)
            step = self.by_name.get(name)
            if carrier is None:
                if step and self.contract['method_name'](name, provider) == function.name:
                    self._fault('no-answers', provider, where,
                                '%s takes steps and its module has no %s.' % (provider, ANSWERS))
                continue
            if seam == 'carrier' and name == 'features':
                returned = [n.value for n in ast.walk(function.node) if isinstance(n, ast.Return)]
                carrier.features = frozenset(ast.literal_eval(returned[0]))
                for extra in sorted(carrier.features):
                    if getattr(self.by_name.get(extra), 'kind', None) != 'feature':
                        self._fault('unknown-step', provider, where,
                                    '%s is not a feature in the contract.' % extra)
                continue
            if (step is None or step.kind in ('feature', 'transport')
                    or self.contract['method_name'](name, provider) != function.name
                    or function.owner != STEP_MODEL[seam]):
                self._fault('unknown-step', provider, where,
                            '%s is not a step core asks for.' % function.name)
                continue
            carrier.methods[name] = function
        for provider, carrier in self.carriers.items():
            carrier.proven = self._proven.get('%s_PROVEN' % provider.upper())
            carrier.has_transport = provider in self._transports

    # ---- what a carrier does about a step ------------------------------
    def takes(self, carrier, step):
        if step.kind == 'transport':
            return carrier.has_transport
        return step.name in (carrier.features if step.kind == 'feature' else carrier.methods)

    def carries_queues(self, carrier):
        return all(self.takes(carrier, step) for step in self.steps if step.kind == 'required')

    def cell(self, carrier, step):
        if self.takes(carrier, step):
            waiting = (carrier.proven is not None and step.kind in ('action', 'feature')
                       and step.name not in carrier.proven)
            return Cell('proof' if waiting else 'works', lines=self.lines(carrier, step))
        answer = carrier.answers.get(step.name)
        if answer is None and step.kind in QUEUE_KINDS and not self.carries_queues(carrier):
            answer = carrier.queues
        return Cell(*answer) if answer else None

    def lines(self, carrier, step):
        """Lines of code in a step, without its docstring, comments and blank lines."""
        function = carrier.methods.get(step.name)
        return len(ast.unparse(_body(function.node)).splitlines()) if function else 0

    def alike(self, step):
        """[(carrier, carrier, percent)] whose code for `step` reads nearly the same."""
        texts = []
        for carrier in self.carriers.values():
            function = carrier.methods.get(step.name)
            if function and self.lines(carrier, step) > 2:
                text = ast.unparse(_body(function.node))
                texts.append((carrier, re.findall(
                    r'\w+|\S', re.sub(re.escape(carrier.provider), 'carrier', text, flags=re.I))))
        pairs = []
        for i, (one, left) in enumerate(texts):
            for other, right in texts[i + 1:]:
                ratio = SequenceMatcher(None, left, right, autojunk=False).ratio()
                if ratio >= ALIKE:
                    pairs.append((one, other, round(ratio * 100)))
        return pairs

    # ---- core ----------------------------------------------------------
    def _is_carrier_module(self, module, seen=()):
        if module in {carrier.module for carrier in self.carriers.values()}:
            return True
        return any(self._is_carrier_module(name, (*seen, module))
                   for name in self.depends.get(module, ()) if name in self.depends and name not in seen)

    def core_modules(self):
        """The modules that stand without any carrier."""
        return {module for module in self.depends if not self._is_carrier_module(module)}

    def names_in_core(self):
        """[(path, line, carriers)] where core compares something with a carrier's name."""
        core = self.core_modules()
        return [(where, line, sorted(named))
                for module, where, line, named in self.compares if module in core]

    def entry(self, step):
        owner, _dot, name = step.entry.rpartition('.')
        return [f for f in self.functions
                if f.module == step.needs and f.owner == owner and f.name == name]

    def _asks(self, function, step):
        """Whether `function` asks for `step`: by name, by a pattern that spells
        it, or through a constant of its class."""
        sign = step.sign or step.name
        texts = set(function.words)
        if function.klass is not None:
            for item in function.klass.body:
                if isinstance(item, ast.Assign) and item.targets[0].id in function.words:
                    texts |= _strings(item)
        return sign in texts or any(
            _pattern(text, r'\{\}|%s').match(sign) for text in texts
            if '{}' in text or '%s' in text)

    def reached(self, name):
        """Whether a route, a button, a scheduled action or the phone leads to
        a method called `name`."""
        seen, todo = set(), [name]
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            if name in self._called or any(like.match(name) for like in self._called_like):
                return True
            for function in self.functions:
                if name in function.words and function.name != name:
                    if function.is_route:
                        return True
                    todo.append(self._leads_to(function.name))
        return False

    def _leads_to(self, name):
        """The method to follow upward from `name`: a carrier's step is called
        by the core method that asks for it."""
        match = STEP_METHOD.match(name)
        step = self.by_name.get(match.group(2)) if match and match.group(3) in self.carriers else None
        return step.entry.rpartition('.')[2] if step else name

    # ---- the rules -----------------------------------------------------
    def problems(self):
        found = list(self.faults)
        core = self.core_modules()
        for step in self.steps:
            functions = self.entry(step) if step.needs in core else []
            if not functions:
                found.append(Problem('no-entry', '', step.name, '%s does not exist.' % step.entry))
            elif not any(self._asks(function, step) for function in functions):
                found.append(Problem('not-asked', '', step.name, '%s never asks for it.' % step.entry))
            elif not self.reached(functions[0].name):
                found.append(Problem('unreached', '', step.name, 'Nothing leads to %s.' % step.entry))
        for carrier in self.carriers.values():
            found += self._carrier_problems(carrier)
        return found

    def _carrier_problems(self, carrier):
        def problem(rule, name, text):
            return Problem(rule, carrier.provider, name, text)

        for name in carrier.answers:
            if name not in self.by_name:
                yield problem('unknown-step', name, 'It is answered and is not in the contract.')
        answers = dict(carrier.answers, **({'QUEUES': carrier.queues} if carrier.queues else {}))
        for name, answer in answers.items():
            text = self._answer_fault(answer)
            if text:
                yield problem('bad-answer', name, text)
        if carrier.queues and self.carries_queues(carrier):
            yield problem('queues-answered', 'QUEUES',
                          'It carries queues now, so each queue step needs its own answer.')
        for step in self.steps:
            if self.takes(carrier, step):
                if step.name in carrier.answers:
                    yield problem('contradiction', step.name,
                                  'It is implemented and answered as %s.' % carrier.answers[step.name][0])
                if step.name in carrier.methods and not self._signature_fits(carrier, step):
                    yield problem('signature', step.name, 'It must take (%s).' % step.args)
            elif self.cell(carrier, step) is None:
                yield problem('unanswered', step.name, 'It is neither implemented nor answered.')

    def _answer_fault(self, answer):
        if not isinstance(answer, tuple) or not all(isinstance(part, str) for part in answer):
            return 'An answer is (state, reason) or (\'build\', reason, size).'
        state, why, size = (*answer, '', '', '')[:3]
        if state not in self.contract['STATES'] or len(answer) > 3:
            return '%s is not a state.' % state
        if not why.strip() or len(why) > REASON_LIMIT:
            return 'The reason is missing or longer than %d characters.' % REASON_LIMIT
        if (size in self.contract['SIZES']) != (state == 'build') or (size and state != 'build'):
            return 'A size belongs to build, and build needs one.'
        return None

    def _signature_fits(self, carrier, step):
        args = carrier.methods[step.name].node.args
        if args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs:
            return False
        names = [arg.arg for arg in args.args][1:]
        optional = len(names) - len(args.defaults)
        return tuple((name, i >= optional) for i, name in enumerate(names)) == \
            self.contract['parameters'](step)


@lru_cache(maxsize=2)
def read(root=ROOT):
    return Source(root)
