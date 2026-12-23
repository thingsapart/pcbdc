# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Imports inside the package go one way: a file may import files of its own layer and of the layers below it,
never of a layer above (docs/architecture.md, docs/diagrams/layers.svg). Every module under python/pcbdc is parsed,
and every import is checked, at the top of a file and inside functions alike; `ALLOWED` lists the exceptions."""

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / 'python/pcbdc'

# Layer of every file, by its name in the package ('circuit' stands for every file of circuit/, and so on).
# 'pcbdc' is the package's __init__.py, which gives a board file its names; 'replay' imports nothing of the
# package and sits with the run, which captures replay packages.
LAYERS = {
    0: ('project', 'physical', 'transmission'),  # base
    1: ('board', 'annotations', 'components', 'functions', 'pin_plan'),  # authoring
    2: ('compiler', 'intent', 'circuit', 'library'),  # compile, checks without layout; reviewed part models
    3: ('engine',),  # engine
    4: ('check', 'kicad_worker', 'audits', 'power_audit', 'artifacts', 'views', 'pressure', 'marks'),  # results
    5: (
        'flow',
        'lowering',
        'stages',
        'ffc',
        'replay',
        'diagnose',
        'export',
        'orient',
        'panel',
    ),  # running a board, explaining, exporting
    6: (
        'cli',
        '__main__',
        'pcbdc',
        'search',
        'bridge',
        'jlc',
        'pick',
        'easyeda',
        'specs',
        'handoff',
        'sim',
        'clean',
    ),  # entry points and the optional groups
}
LAYER = {name: rank for rank, names in LAYERS.items() for name in names}

# (importer, imported, reason): imports that go from a lower layer to a higher one on purpose.
ALLOWED = [
    ('board', 'intent', 'Board.relate, Board.group: the kinds of relationship and group are defined in intent.py'),
    ('board', 'circuit', "Board.circuit, Board.circuit_report: the board's circuit Spec and report, on first use"),
    ('annotations', 'circuit', 'findings: the circuit rows are part of the netlist verdicts'),
    ('components', 'circuit', 'Integration.circuit: the circuit Spec inside a component definition'),
    ('pin_plan', 'circuit', 'apply: the circuit rows are refreshed after pin swaps'),
    ('intent', 'engine', 'relationship: the engine option passive_levers chooses default distances'),
    ('flow', 'sim', 'simulate_layout, measure_support_paths: analyses and datasheet needs on the routed copper'),
]


def module_name(path):
    """'circuit' for every file of circuit/, else the file's stem; 'pcbdc' for the package's __init__.py."""
    parts = path.relative_to(PACKAGE).parts
    if len(parts) > 1:
        return parts[0]
    return 'pcbdc' if parts[0] == '__init__.py' else path.stem


def _is_type_checking(node):
    """An `if TYPE_CHECKING:` block."""
    test = getattr(node, 'test', None)
    return isinstance(node, ast.If) and (
        (isinstance(test, ast.Name) and test.id == 'TYPE_CHECKING')
        or (isinstance(test, ast.Attribute) and test.attr == 'TYPE_CHECKING')
    )


def imported_names(path):
    """(name, line) of every package file this file imports. A bare name of a sibling file counts too: that is
    how kicad_worker.py imports its siblings under KiCad's own Python."""
    siblings = {p.stem for p in PACKAGE.glob('*.py')} | {p.name for p in PACKAGE.iterdir() if p.is_dir()}
    tree = ast.parse(path.read_text(), str(path))
    typing_only = {id(inner) for block in ast.walk(tree) if _is_type_checking(block) for inner in ast.walk(block)}
    for node in ast.walk(tree):
        if id(node) in typing_only:
            continue  # imported for annotations only; nothing is loaded at run time
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            targets = [node.module]
            if node.module == 'pcbdc':
                targets = ['pcbdc.' + alias.name for alias in node.names]
        else:
            continue
        for target in targets:
            parts = target.split('.')
            if parts[0] == 'pcbdc':
                if len(parts) == 1 or parts[1] not in siblings:
                    yield 'pcbdc', node.lineno
                else:
                    yield parts[1], node.lineno
            elif parts[0] in siblings and path.parent == PACKAGE:
                yield parts[0], node.lineno


def upward_imports():
    """{(importer, imported): [file:line, ...]} of every import from a lower layer to a higher one."""
    found = {}
    for path in sorted(PACKAGE.rglob('*.py')):
        importer = module_name(path)
        for imported, line in imported_names(path):
            if LAYER[imported] > LAYER[importer]:
                found.setdefault((importer, imported), []).append(f'{path.relative_to(PACKAGE)}:{line}')
    return found


class Layers(unittest.TestCase):
    def test_every_file_has_a_layer(self):
        missing = sorted({module_name(p) for p in PACKAGE.rglob('*.py')} - set(LAYER))
        self.assertEqual(missing, [], 'add these files to LAYERS (and to docs/architecture.md)')

    def test_imports_go_down(self):
        allowed = {(a, b) for a, b, _ in ALLOWED}
        wrong = {pair: where for pair, where in upward_imports().items() if pair not in allowed}
        self.assertEqual(wrong, {}, 'imports from a lower layer to a higher one')

    def test_allowed_rows_are_still_needed(self):
        found = upward_imports()
        self.assertEqual([row for row in ALLOWED if (row[0], row[1]) not in found], [])

    def test_architecture_lists_the_allowed_rows(self):
        """docs/architecture.md has the same exceptions table: one row per ALLOWED row, with its reason."""
        text = (PACKAGE.parents[1] / 'docs/architecture.md').read_text()
        rows = [line for line in text.splitlines() if line.startswith('| `') and ' | `' in line]
        table = []
        for line in rows:
            where, imported, reason = (cell.strip() for cell in line.strip('|').split('|'))
            if where.split('`')[1].removesuffix('.py').rstrip('/') in LAYER:
                table.append((where.split('`')[1].removesuffix('.py'), imported.strip('`'), reason))
        self.assertEqual(table, [(a, b, r) for a, b, r in ALLOWED])


if __name__ == '__main__':
    unittest.main()
