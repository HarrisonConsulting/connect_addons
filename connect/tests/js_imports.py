#!/usr/bin/env python3
"""Find JavaScript imports that name no file, in every module of an addons directory.

A module whose import names no file never starts in the browser, and an install
does not notice. This reads files only, so it covers modules that are not
installed. An import of a module outside the given directories is not judged.

    python3 connect/tests/js_imports.py [ADDONS_DIR]...
"""
import re
import sys
from pathlib import Path

IMPORT = re.compile(r"""^[ \t]*(?:import|export)\b(?:[^;"'`]*?\bfrom)?\s*["']([^"'\n]+)["']""", re.M)
ALIAS = re.compile(r'@odoo-module[^\n]*\balias=([\w@/.-]+)')
COMMENT = re.compile(r'^\s*/\*.*?\*/|^\s*//[^\n]*', re.M | re.S)


def modules(roots):
    """Module directories by name; the first root that holds one wins."""
    found = {}
    for root in roots:
        for manifest in sorted(Path(root).glob('*/__manifest__.py')):
            found.setdefault(manifest.parent.name, manifest.parent)
    return found


def sources(module):
    static = module / 'static'
    return [path for path in sorted(static.rglob('*.js')) if 'lib' not in path.relative_to(static).parts]


def broken_imports(root, others=()):
    """(file, import) for each import in the modules of `root` that names no file."""
    known = modules([root, *others])
    ours = {path: path.read_text(encoding='utf-8') for module in modules([root]).values() for path in sources(module)}
    aliases = {alias for text in ours.values() for alias in ALIAS.findall(text)}
    broken = []
    for path, text in ours.items():
        for name in IMPORT.findall(COMMENT.sub('', text)):
            if name in aliases:
                continue
            if name.startswith('.'):
                target = path.parent / name
            elif name.startswith('@') and name[1:].split('/')[0] in known:
                module, _sep, rest = name[1:].partition('/')
                target = known[module] / 'static' / 'src' / rest
            else:
                continue
            if not (target.is_file() or target.with_name(target.name + '.js').is_file()):
                broken.append((str(path.relative_to(root)), name))
    return broken


if __name__ == '__main__':
    roots = sys.argv[1:] or [Path(__file__).resolve().parents[2]]
    found = broken_imports(*roots[:1], others=roots[1:])
    for source, name in found:
        print('%s imports %s, which names no file' % (source, name))
    sys.exit(1 if found else 0)
