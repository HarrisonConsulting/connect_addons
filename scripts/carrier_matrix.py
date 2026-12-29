#!/usr/bin/env python3
"""What each phone carrier can do in Connect, drawn from the source.

    python3 scripts/carrier_matrix.py               readable text
    python3 scripts/carrier_matrix.py --html        one page to open in a browser
    python3 scripts/carrier_matrix.py --body        the same page without its shell
    python3 scripts/carrier_matrix.py --json        everything, for another program
    python3 scripts/carrier_matrix.py --check       only what breaks the contract

It reads the addons as text, so it needs no Odoo, no database and no network.
The output holds no time and no commit, so the same source always draws the
same page. Exit status: 0 when every carrier meets the contract, 1 when one
does not, 2 when the source cannot be read.
"""

import argparse
import importlib.util
import json
import sys
from collections import Counter
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORDS = {
    'works': 'Yes', 'proof': 'Needs a live call', 'build': 'To build',
    'cannot': 'Cannot', 'not_needed': 'Not needed', 'not_studied': 'Not studied',
    'unanswered': 'No answer',
}
WEIGHT = {'small': 1, 'medium': 3, 'large': 9}
QUEUES = 'Queues, callbacks and campaigns'
STYLE = """body{font:16px/1.5 system-ui,sans-serif;max-width:62rem;margin:2rem auto;padding:0 1rem}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;vertical-align:top;padding:.35rem .8rem .35rem 0;border-bottom:1px solid #8886}
.tw{overflow-x:auto}code{font-size:.85em}"""


def load(root):
    spec = importlib.util.spec_from_file_location(
        'carrier_source', Path(root) / 'connect' / 'tests' / 'carrier_source.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.read(Path(root).resolve())


def glance(cells):
    """One short answer for everything a person needs for one thing."""
    states = [cell['state'] if cell else 'unanswered' for cell in cells]
    missing = [state for state in states if state not in ('works', 'proof', 'not_needed')]
    live = ', after a live call' if 'proof' in states else ''
    if not missing:
        return 'After a live call' if live else 'Yes'
    if len(missing) == len(states):
        return WORDS[missing[0]] if len(set(missing)) == 1 and missing[0] != 'build' else 'No'
    return '%d of %d%s' % (len(states) - len(missing), len(states), live)


def next_up(source, groups, steps, carrier):
    """What to build for `carrier`: the groundwork the rest stands on, then
    least work first, and of equal work the one that opens more steps."""
    todo = {}
    for step in steps:
        cell = step['cells'][carrier.provider]
        if cell and cell['state'] == 'build':
            blanket = carrier.queues and step['name'] not in carrier.answers and step['kind'] != 'softphone'
            todo.setdefault(QUEUES if blanket else dict(groups)[step['group']], []).append((step, cell))
    items = []
    for title, found in todo.items():
        whole = title == QUEUES
        items.append({
            'title': title,
            'first': title == dict(groups)['base'],
            'work': WEIGHT[found[0][1]['size']] if whole else sum(WEIGHT[c['size']] for _s, c in found),
            'opens': len(found),
            'steps': [{'label': 'All of its steps', 'why': found[0][1]['why'], 'size': found[0][1]['size']}] if whole
                     else [{'label': s['label'], 'why': c['why'], 'size': c['size']} for s, c in found],
        })
    return sorted(items, key=lambda item: (
        not item['first'], item['work'], -item['opens'], item['title']))


def matrix(source):
    groups = source.contract['GROUPS']
    carriers = sorted(source.carriers.values(), key=lambda c: (
        -sum(source.takes(c, step) for step in source.steps), c.label))
    order = [key for key, _title in groups]
    steps = [{
        'name': step.name, 'kind': step.kind, 'group': step.group, 'label': step.label,
        'meaning': step.meaning, 'args': step.args, 'returns': step.returns, 'asked_by': step.entry,
        'cells': {c.provider: (source.cell(c, step) or None) and source.cell(c, step)._asdict()
                  for c in carriers},
        'alike': [{'carriers': [one.provider, other.provider], 'percent': percent}
                  for one, other, percent in source.alike(step)],
    } for step in sorted(source.steps, key=lambda step: order.index(step.group))]
    named = Counter()
    for where, _line, names in source.names_in_core():
        for name in names:
            named[where, name] += 1
    return {
        'schema': 'connect-carrier-matrix/1',
        'carriers': [{'provider': c.provider, 'label': c.label, 'module': c.module} for c in carriers],
        'groups': [{
            'key': key, 'title': title,
            'glance': {c.provider: glance([s['cells'][c.provider] for s in steps if s['group'] == key])
                       for c in carriers},
        } for key, title in groups],
        'steps': steps,
        'next': {c.provider: next_up(source, groups, steps, c) for c in carriers},
        'names_in_core': [{'path': path, 'carrier': name, 'times': times}
                          for (path, name), times in sorted(named.items())],
        'problems': [problem._asdict() for problem in source.problems()],
    }


def reasons(data, provider, state):
    """[(why, [labels])] for the steps `provider` answers with `state`."""
    found = {}
    for step in data['steps']:
        cell = step['cells'][provider]
        if cell and cell['state'] == state:
            found.setdefault(cell['why'], []).append(step['label'])
    return list(found.items())


def said(labels):
    return ', '.join(labels) if len(labels) < 7 else '%d queue steps' % len(labels)


def sections(data):
    """The page as [(title, blocks)]; a block is a paragraph, a list or a table."""
    carriers = data['carriers']
    heads = [c['label'] for c in carriers]
    titles = {g['key']: g['title'] for g in data['groups']}
    yield 'At a glance', [
        ('table', ['What a person does'] + heads,
         [[g['title']] + [g['glance'][c['provider']] for c in carriers] for g in data['groups']])]
    blocks = []
    for carrier in carriers:
        provider = carrier['provider']
        items = [(item['title'], ['%s, %s: %s' % (s['label'], s['size'], s['why'])
                                  for s in item['steps']]) for item in data['next'][provider]]
        waiting = [titles[key] for key in titles if any(
            s['group'] == key and (s['cells'][provider] or {}).get('state') == 'proof'
            for s in data['steps'])]
        blocks.append(('head', carrier['label']))
        if waiting:
            blocks.append(('text', 'Built, and waiting for a live call: %s.' % '; '.join(waiting)))
        if items:
            blocks.append(('list', items))
        rest = [(lead, ['%s: %s' % (said(labels), why) for why, labels in reasons(data, provider, state)])
                for state, lead in (('cannot', 'Cannot'), ('not_studied', 'Not studied yet'),
                                    ('not_needed', 'Not needed'))]
        rest = [(lead, lines) for lead, lines in rest if lines]
        if not items:
            blocks.append(('text', 'Nothing is ready to build until someone has looked.'
                           if any(lead == 'Not studied yet' for lead, _lines in rest)
                           else 'Nothing to build.'))
        if rest:
            blocks.append(('notes', rest))
    yield 'What to build next', blocks
    rows, group = [], None
    for step in data['steps']:
        if step['group'] != group:
            group = step['group']
            rows.append([titles[group]])
        rows.append([step['label']] + [
            WORDS[step['cells'][c['provider']]['state']] if step['cells'][c['provider']] else 'No answer'
            for c in carriers])
    yield 'Every step', [('table', ['Step'] + heads, rows)]
    named = {c['provider']: c['label'] for c in carriers}
    twins = sorted(((pair['percent'], step['label'], ' and '.join(named[name] for name in pair['carriers']))
                    for step in data['steps'] for pair in step['alike']), key=lambda twin: (-twin[0], twin[1]))
    blocks = [
        ('text', 'Lines of code in each step itself, without the helpers it calls.'),
        ('table', ['Method', 'Asked for by'] + heads,
         [[('code', step['name']), ('code', step['asked_by'].replace('connect.', '', 1))]
          + [str((step['cells'][c['provider']] or {}).get('lines') or '') for c in carriers]
          for step in data['steps'] if step['kind'] not in ('feature', 'transport')])]
    if twins:
        blocks += [
            ('text', 'Two carriers have nearly the same code here, so the work belongs in shared code.'),
            ('table', ['Step', 'Carriers', 'Alike'],
             [[label, who, '%d%%' % percent] for percent, label, who in twins])]
    if data['names_in_core']:
        blocks += [
            ('text', 'Shared code that asks for a carrier by name. Look at each before adding a '
                     'carrier. It is found in comparisons, search filters, values handed to a call '
                     'and module names, so a name built from parts is not listed.'),
            ('table', ['File', 'Carrier', 'Times'],
             [[('code', n['path']), named[n['carrier']], str(n['times'])]
              for n in data['names_in_core']])]
    yield 'For whoever builds it', blocks


def plain(cell):
    return cell[1] if isinstance(cell, tuple) else cell


def as_text(data):
    out = []
    for title, blocks in sections(data):
        out += ['', title, '=' * len(title), '']
        for block in blocks:
            if block[0] == 'head':
                out += ['', block[1], '-' * len(block[1])]
            elif block[0] == 'text':
                out.append(block[1])
            elif block[0] in ('list', 'notes'):
                for i, (lead, lines) in enumerate(block[1], 1):
                    out.append('%s%s' % ('%d. ' % i if block[0] == 'list' else '', lead))
                    out += ['   - ' + line for line in lines]
            else:
                rows = [[plain(cell) for cell in row] for row in [block[1]] + block[2]]
                widths = [max(len(row[i]) for row in rows if len(row) > 1) for i in range(len(rows[0]))]
                for row in rows:
                    line = '  '.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
                    out += ['', row[0]] if len(row) == 1 else ['  ' + line]
    return '\n'.join(out).strip() + '\n'


def as_body(data):
    def cell(value):
        return '<code>%s</code>' % escape(value[1]) if isinstance(value, tuple) else escape(value)

    out = []
    for number, (title, blocks) in enumerate(sections(data)):
        out.append('<h2%s>%s</h2>' % (' class="chap"' if number else '', escape(title)))
        for block in blocks:
            if block[0] == 'head':
                out.append('<h3>%s</h3>' % escape(block[1]))
            elif block[0] == 'text':
                out.append('<p>%s</p>' % escape(block[1]))
            elif block[0] in ('list', 'notes'):
                tag = 'ol' if block[0] == 'list' else 'ul'
                out.append('<%s>%s</%s>' % (tag, ''.join(
                    '<li><strong>%s</strong><ul>%s</ul></li>' % (
                        escape(lead), ''.join('<li>%s</li>' % escape(line) for line in lines))
                    for lead, lines in block[1]), tag))
            else:
                rows = ''.join(
                    '<tr><td colspan="%d"><strong>%s</strong></td></tr>' % (len(block[1]), escape(row[0]))
                    if len(row) == 1 else '<tr>%s</tr>' % ''.join('<td>%s</td>' % cell(c) for c in row)
                    for row in block[2])
                out.append('<div class="tw"><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (
                    ''.join('<th>%s</th>' % escape(head) for head in block[1]), rows))
    return '\n'.join(out) + '\n'


def as_html(data):
    title = 'What each phone carrier can do in Connect'
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><title>%s</title><style>%s</style></head>'
            '<body><h1>%s</h1>\n%s</body></html>\n' % (title, STYLE, title, as_body(data)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default=ROOT, help='the addons checkout to read')
    shape = parser.add_mutually_exclusive_group()
    for name in ('html', 'body', 'json', 'check'):
        shape.add_argument('--' + name, action='store_true')
    args = parser.parse_args(argv)
    try:
        data = matrix(load(args.root))
    except (OSError, SyntaxError, ValueError, KeyError) as error:
        print('The source cannot be read: %s' % error, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(data, indent=1, sort_keys=True))
    elif args.html or args.body:
        print((as_html if args.html else as_body)(data), end='')
    elif not args.check:
        print(as_text(data), end='')
    for problem in data['problems']:
        print('%s: %s%s: %s' % (problem['rule'], problem['provider'] and problem['provider'] + ' ',
                                problem['where'], problem['text']), file=sys.stderr)
    return 1 if data['problems'] else 0


if __name__ == '__main__':
    sys.exit(main())
