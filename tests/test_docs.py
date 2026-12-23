# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The documents name only things that exist: files, modules and attributes, in Markdown and in the diagrams;
and the quick reference lists exactly the methods, commands and options the code has.

Every Markdown file under docs/ and .agents/skills/ (and the main documents and third-party notices)
and every SVG under docs/diagrams/ is read, and three kinds of reference are checked:

  paths      repository-relative paths that look like sources (python/pcbdc/...py, native/..., schema/...,
             tests/..., docs/...md) exist; relative Markdown links resolve from the linking file
  names      backticked dotted names that start with `pcbdc.` import and resolve attribute by attribute
  diagrams   bare file names in SVG text (compiler.py, router.cpp) exist under python/pcbdc/, native/ or schema/

A name with a placeholder (`*`, `<...>`, `{...}`, `NAME`, an upper-case word) is not checked. EXAMPLES lists the
user files that documents show on purpose and that do not exist in this repository.

docs/reference.md has generated tables between `<!-- generated: KIND -->` and `<!-- end generated -->`: the
public methods of `Board` (board.py) and of `Annotations` (annotations.py), the `pcbdc` commands (cli.py), the
recipe options (the `Recipe` table of flow.py) and the engine options (native/options.hpp). The test compares
the names in each table with the code; the meanings may be edited by hand. To regenerate the tables:

    PYTHONPATH=python python3 -m unittest tests.test_docs
    PYTHONPATH=python python3 tests/test_docs.py --tables      # prints every generated table, to paste
"""

import ast
import dataclasses
import importlib
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# User files that documents show as examples (they live in a hardware project, not here).
EXAMPLES = {'boards/main_board.py', 'main_board.py', 'boards/panel_board.py', 'tools/route_all.py', 'tools/evaluate.py'}

# Documents excluded from the checks. Keep it empty: a document that names something wrong is fixed instead.
NOT_YET_CHECKED: set[str] = set()

PATH = re.compile(
    r'(?<![\w./-])((?:python/pcbdc/[\w/.*{},-]*\.py)|(?:native/[\w/.*{},-]*\w)|(?:schema/[\w/.*{},-]*\w)'
    r'|(?:tests/[\w/.*{},-]*[\w*])|(?:docs/[\w/.*{},-]*\.md))'
)
LINK = re.compile(r'\]\(([^)#\s]+)(?:#[^)]*)?\)')
NAME = re.compile(r'`(pcbdc(?:\.\w+)+)[`(\[]')
BARE = re.compile(r'(?<![\w/.-])([A-Za-z_][\w-]*\.(?:py|hpp|cpp|h|fbs))(?![\w])')
PLACEHOLDER = re.compile(r'[*<>{}]|\b[A-Z][A-Z_]{2,}\b|\.\.\.')
FILE_SUFFIXES = ('toml', 'json', 'md', 'py', 'txt', 'csv', 'svg', 'png')


def documents():
    """The Markdown files and diagrams this test reads, repository-relative."""
    found = sorted(ROOT.glob('docs/**/*.md')) + [
        ROOT / 'README.md',
        ROOT / 'THIRD_PARTY_NOTICES.md',
        ROOT / 'examples/usbc-breadboard-power-opus-55/assets/footprints/Breadboard.pretty/LICENSE.md',
        ROOT / 'AGENTS.md',
        ROOT / 'CONTRIBUTING.md',
        ROOT / 'native/README.md',
    ]
    found += sorted(ROOT.glob('.agents/skills/**/*.md'))
    found += sorted(ROOT.glob('LICENSES/*.md'))
    found += sorted(ROOT.glob('docs/diagrams/*.svg'))
    return [p for p in found if p.exists() and str(p.relative_to(ROOT)) not in NOT_YET_CHECKED]


def svg_text(path):
    """The text of the <text> elements of an SVG, one line each, with entities decoded."""
    lines = re.findall(r'<text[^>]*>(.*?)</text>', path.read_text(), re.DOTALL)
    lines = [re.sub(r'<[^>]+>', '', line) for line in lines]
    return '\n'.join(line.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&') for line in lines)


def resolves(dotted):
    """True when the longest importable prefix of `dotted` is a module and the rest are attributes of it."""
    parts = dotted.split('.')
    for cut in range(len(parts), 0, -1):
        try:
            value = importlib.import_module('.'.join(parts[:cut]))
        except ModuleNotFoundError:
            continue
        for attribute in parts[cut:]:
            if not hasattr(value, attribute):
                return False
            value = getattr(value, attribute)
        return True
    return False


class Documents(unittest.TestCase):
    def test_claude_skills_resolve_to_shared_skills(self):
        definitions = sorted((ROOT / '.agents/skills').glob('*/SKILL.md'))
        self.assertTrue(definitions)
        for definition in definitions:
            skill = definition.parent
            with self.subTest(skill=skill.name):
                alias = ROOT / '.claude/skills' / skill.name
                self.assertTrue(alias.is_symlink())
                self.assertFalse(alias.readlink().is_absolute())
                self.assertEqual(alias.resolve(strict=True), skill.resolve(strict=True))

    def test_paths_exist(self):
        for path in documents():
            text = svg_text(path) if path.suffix == '.svg' else path.read_text()
            rel = str(path.relative_to(ROOT))
            for match in PATH.findall(text):
                if match not in EXAMPLES and not PLACEHOLDER.search(match):
                    self.assertTrue((ROOT / match.rstrip('.')).exists(), f'{rel} names {match}, which does not exist')
            if path.suffix == '.md':
                for link in LINK.findall(text):
                    if '://' in link or link.startswith('mailto:'):
                        continue
                    self.assertTrue((path.parent / link).exists(), f'{rel} links to {link}, which does not exist')

    def test_dotted_names_resolve(self):
        for path in documents():
            text = svg_text(path) if path.suffix == '.svg' else path.read_text()
            for name in NAME.findall(text):
                if PLACEHOLDER.search(name) or name.rsplit('.', 1)[-1] in FILE_SUFFIXES:
                    continue
                self.assertTrue(resolves(name), f'{path.relative_to(ROOT)} names `{name}`, which does not resolve')

    def test_diagram_file_names_exist(self):
        files = {p.name for d in ('python/pcbdc', 'native', 'schema') for p in (ROOT / d).rglob('*') if p.is_file()}
        diagrams = sorted(ROOT.glob('docs/diagrams/*.svg'))
        for path in diagrams:
            for name in BARE.findall(svg_text(path)):
                if name not in EXAMPLES:
                    self.assertIn(name, files, f'{path.relative_to(ROOT)} names {name}, which is not a source file')

    def test_every_diagram_is_embedded(self):
        texts = '\n'.join(p.read_text() for p in ROOT.glob('docs/**/*.md'))
        for path in sorted(ROOT.glob('docs/diagrams/*.svg')):
            self.assertIn('diagrams/' + path.name, texts, f'{path.name} is not embedded in any document')


# ---- The generated tables of docs/reference.md ----

BAR = '\\|'  # a | inside a table cell
BANNER = re.compile(r'\s*# -{2,4} (?:Part \d+: )?(.+?) -*$')


def method_groups(path, cls):
    """The public methods of class `cls` in `path`, in source order: [(group, [(name, signature, meaning)])],
    a group for each banner comment; a property is listed by its name alone."""
    lines = (ROOT / path).read_text().splitlines()
    node = next(n for n in ast.parse('\n'.join(lines)).body if isinstance(n, ast.ClassDef) and n.name == cls)
    banners = [(i + 1, m.group(1)) for i, line in enumerate(lines) if (m := BANNER.match(line))]
    groups = []
    for item in node.body:
        if not isinstance(item, ast.FunctionDef) or item.name.startswith('_'):
            continue
        group = ([text for line, text in banners if line < item.lineno] or [''])[-1]
        if not groups or groups[-1][0] != group:
            groups.append((group, []))
        prop = any(isinstance(d, ast.Name) and d.id == 'property' for d in item.decorator_list)
        signature = item.name if prop else f'{item.name}({parameters(item.args)})'
        groups[-1][1].append((item.name, signature, first_sentence(ast.get_docstring(item))))
    return groups


def parameters(args):
    """The parameters of a function without type hints: 'a, b=1, *, c, **d'."""
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults
    out = [p.arg + ('=' + ast.unparse(d) if d else '') for p, d in zip(positional, defaults) if p.arg != 'self']
    if args.vararg:
        out.append('*' + args.vararg.arg)
    elif args.kwonlyargs:
        out.append('*')
    out += [p.arg + ('=' + ast.unparse(d) if d else '') for p, d in zip(args.kwonlyargs, args.kw_defaults)]
    if args.kwarg:
        out.append('**' + args.kwarg.arg)
    return ', '.join(out)


def first_sentence(text):
    text = ' '.join((text or '').split())
    match = re.search(r'(?<!e\.g)(?<!i\.e)\.(\s|$)', text)
    return (text[: match.start() + 1] if match else text).replace('|', '\\|')


def commands():
    from pcbdc import cli

    return [(c.name, c.help) for c in cli.commands()]


def recipe_options():
    """[(group, [(name, flag, default, meaning)])] from the Recipe table of flow.py."""
    from pcbdc import flow

    groups = []
    for f in dataclasses.fields(flow.Recipe):
        if f.name in flow.OPTION_GROUPS or not groups:
            groups.append((flow.OPTION_GROUPS.get(f.name, ''), []))
        meta = f.metadata
        flag = '--' + (meta['flag'] or f.name).replace('_', '-')
        default = {} if f.default is dataclasses.MISSING else f.default
        if meta['choices']:
            meaning = f'{meta["meaning"]}; one of {", ".join(meta["choices"])}'
        else:
            meaning = meta['meaning']
        groups[-1][1].append((f.name, flag, default, meaning.replace('|', '\\|')))
    return groups


def engine_options():
    """[(name, kind, text)] from option_table in native/options.hpp; names in lower case, as Python sets them."""
    text = (ROOT / 'native/options.hpp').read_text()
    return [(n.lower(), k, t) for n, k, t in re.findall(r'^\s*\{"(\w+)", "(\w+)", "(.*)"\},', text, re.MULTILINE)]


def heading(group):
    """A banner as a heading: capitalised, unless it starts with a name from the code (check())."""
    return group if '(' in group.split()[0] else group[0].upper() + group[1:]


def tables():
    """Every generated table of docs/reference.md, as {kind: Markdown}."""
    out = {}
    for kind, path, cls in (('board', 'python/pcbdc/board.py', 'Board'),
                            ('annotations', 'python/pcbdc/annotations.py', 'Annotations')):  # fmt: skip
        text = []
        for group, rows in method_groups(path, cls):
            text += [f'**{heading(group)}**', '', '| Method | Meaning |', '|---|---|']
            text += [f'| `{signature}` | {meaning} |' for _, signature, meaning in rows] + ['']
        out[kind] = '\n'.join(text).rstrip()
    out['commands'] = '\n'.join(['| Command | What it does |', '|---|---|'] +
                                 [f'| `pcbdc {name}` | {text} |' for name, text in commands()])  # fmt: skip
    text = []
    for group, rows in recipe_options():
        text += [f'**{heading(group)}**', '', '| Option | Flag | Default | Meaning |']
        text += ['|---|---|---|---|'] + [f'| `{n}` | `{f}` | `{d}` | {m} |' for n, f, d, m in rows] + ['']
    out['recipe'] = '\n'.join(text).rstrip()
    rows = [f'| `{name}` | {kind} | {meaning.replace("|", BAR)} |' for name, kind, meaning in engine_options()]
    out['engine'] = '\n'.join(['| Option | Kind | Meaning |', '|---|---|---|', *rows])
    return out


def listed(kind):
    """The names in the first column of the generated table `kind` of docs/reference.md."""
    text = (ROOT / 'docs/reference.md').read_text()
    match = re.search(rf'<!-- generated: {kind} -->(.*?)<!-- end generated -->', text, re.DOTALL)
    if not match:
        return None
    return re.findall(r'^\| `(?:pcbdc )?(\w+)', match.group(1), re.MULTILINE)


class Reference(unittest.TestCase):
    def check(self, kind, names):
        found = listed(kind)
        self.assertIsNotNone(found, f'docs/reference.md has no generated table {kind}')
        self.assertEqual(sorted(found), sorted(names), f'the {kind} table of docs/reference.md is out of date; '
                         'regenerate it with python3 tests/test_docs.py --tables')  # fmt: skip

    def test_board_methods(self):
        self.check('board', [n for _, rows in method_groups('python/pcbdc/board.py', 'Board') for n, *_ in rows])

    def test_annotation_methods(self):
        rows = method_groups('python/pcbdc/annotations.py', 'Annotations')
        self.check('annotations', [n for _, group in rows for n, *_ in group])

    def test_commands(self):
        self.check('commands', [name for name, _ in commands()])

    def test_recipe_options(self):
        self.check('recipe', [name for _, rows in recipe_options() for name, *_ in rows])

    def test_engine_options(self):
        self.check('engine', [name for name, *_ in engine_options()])


if __name__ == '__main__':
    if sys.argv[1:] == ['--tables']:
        for kind, text in tables().items():
            print(f'<!-- generated: {kind} -->\n\n{text}\n\n<!-- end generated -->\n')
    else:
        unittest.main()
