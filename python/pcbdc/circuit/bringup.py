# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The first-power-on sheet: what to measure on the first boards, where to probe and what value to expect, read
from the circuit report. It adds, changes and judges no row; it only arranges what the checks produced.

    sheet = collect(board)                     # plain data, schema pcbdc-first-power-on/1
    text = markdown(sheet)                     # the bench sheet
    write(board, 'bench')                      # first-power-on.md and first-power-on.json in bench/

    pcbdc circuit BOARD --bringup DIRECTORY    # the same from the command line (also with --system)

The sheet leads with the rows that fail ("Do not power before resolving"), then one section per operating mode in
declared order: the setup as the mode states it and a table of measurements, each with its probe pads, the range
the DC solve gives and the rows it backs. It closes with every unverified row as a checklist ("To establish on the
bench"). A value is shown only where a row that is not unverified solved it on verified part data; elsewhere the
line says "not established" and names the missing fact. The rules are in RULES and printed in the sheet.

Parts
  1. The sheet as data: write, collect
  2. Measurements of one mode: nodes, quantities, the expected value and its basis
  3. Where to probe
  4. The sheet for a reader: markdown
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pcbdc.board import Board, Report
from pcbdc.circuit import netlists
from pcbdc.circuit.graph import Graph
from pcbdc.circuit.options import substitute as substitution
from pcbdc.circuit.report import Subject, _checkout, _table
from pcbdc.circuit.report import collect as collect_report

SCHEMA = 'pcbdc-first-power-on/1'
NAME = 'first-power-on'
RULES = dict(
    nodes='Per mode: its rails, then every net that an expectation of the mode states a voltage on (level, margin, '
    'enabled, disabled), then one line per other expectation (current, state, ratings, resistance, edge time, '
    'contention) with its own figure. Check points and crossings sweep a condition and are not listed.',
    probe='Per net up to two pads, in this order: a contact of a part modelled as a connector of one contact '
    '(a test point), a contact of another connector, a pad of a two-pad part, any other pad; within each by '
    'reference and pad number.',
    expected='A rail shows the level and tolerance the mode states. Any other value is the DC solve of a row '
    'that is not unverified and whose parts have verified pad and electrical claims; otherwise the line reads '
    '"not established: measure and record" with the missing fact.',
    currents='No input current is given: the solve covers only the part of the circuit each expectation reaches, '
    'not the whole load of a rail.',
)
NO_MODES = (
    'No operating mode is declared, so no measurement can be listed: declare them with board.circuit.mode(...) '
    '(docs/circuit/guide.md).'
)
_VOLTAGE = ('level', 'margin', 'enabled', 'disabled')  # expectations judged on the voltage of one node
_SWEPT = ('points', 'crossings', 'preconditions')  # not one bench reading: in the checklist when not passing

# ---- Part 1: the sheet as data ----


def write(subjects: Subject | Sequence[Subject], directory: str | Path, **options: Any) -> Report:
    """collect(subjects, **options), stored as first-power-on.md and first-power-on.json in the directory."""
    sheet = collect(subjects, **options)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f'{NAME}.json').write_text(json.dumps(sheet, indent=1) + '\n')
    (directory / f'{NAME}.md').write_text(markdown(sheet))
    return sheet


def collect(subjects: Subject | Sequence[Subject], *, data: Report | None = None, **options: Any) -> Report:
    """The bench sheet of Boards and row sources as one JSON value (schema pcbdc-first-power-on/1). options: those
    of report.collect (variant, selections, designs, substitute, ...); data: the circuit report already collected
    for the same subjects and options, else it is collected here. The probe pads come from each Board's netlist
    (the variant asked, else its first) and from a row source's graph() where it has one (a system)."""
    subjects = list(subjects) if isinstance(subjects, (list, tuple)) else [subjects]
    data = data or collect_report(subjects, **options)
    graphs = {subject.name: _graph(subject, options) for subject in subjects}
    rows = data['contracts']
    return dict(
        schema=SCHEMA,
        name=data['name'],
        subjects=data['subjects'],
        runtime=data['runtime'],
        boards=[{k: b[k] for k in ('name', 'variant', 'stage', 'netlist_sha256')} for b in data['inputs']['boards']],
        rules=RULES,
        blocking=[_item(r) for r in rows if r['status'] == 'fail'],
        modes=[_mode(graphs.get(subject), subject, group) for (subject, _, _), group in _modes(rows).items()],
        establish=[_item(r) for r in rows if r['status'] == 'unverified'],
    )


def _graph(subject, options):
    """The graph whose pads are named as probes, or None where the subject has no netlist (plain rows)."""
    change = substitution(options.get('substitute'))
    if isinstance(subject, Board):
        design = (options.get('designs') or {}).get(subject.name)
        chosen = dict(variant=options.get('variant'), selections=options.get('selections'), design=design)
        return Graph(netlists(subject, substitute=change, **chosen)[0])
    subject = change(subject) if change else subject
    return subject.graph() if callable(getattr(subject, 'graph', None)) else None


def _modes(rows):
    """{(subject, mode, its conditions): [rows]} in the order the rows give, which is the declared order."""
    found = {}
    for r in rows:
        conditions = r['evidence'].get('conditions')
        if isinstance(conditions, dict) and 'rails' in conditions:
            key = (r['subject'], r['evidence']['mode'], json.dumps(conditions, sort_keys=True))
            found.setdefault(key, []).append(r)
    return found


def _item(r):
    return dict(subject=r['subject'], id=r['id'], cls=r['cls'], reason=r['reason'])


# ---- Part 2: measurements of one mode ----


def _mode(graph, subject, rows):
    conditions = rows[0]['evidence']['conditions']
    lines = [
        _line(graph, net, [], expected=_span([volts * (1 - tol), volts * (1 + tol)]), basis='stated by the mode')
        for net, (volts, tol) in conditions['rails'].items()
    ]
    nodes = {}
    for r in rows:
        node = r['evidence']['checks'][0].get('node') if r['evidence']['expectation'] in _VOLTAGE else None
        if node is not None:
            nodes.setdefault(node, []).append(r)
    lines += [_node(graph, node, backing) for node, backing in nodes.items()]
    lines += [_quantity(graph, r) for r in rows if r['evidence']['expectation'] not in (*_VOLTAGE, *_SWEPT)]
    return dict(
        subject=subject,
        mode=conditions['name'],
        reason=conditions.get('reason', ''),
        setup=_setup(conditions),
        measurements=lines,
    )


def _setup(c):
    """The conditions of a mode in plain words, as it states them."""
    level = lambda volts, tol: f'{_v(volts)} V' + (f' ±{_v(tol * 100)} %' if tol else '')
    said = [
        ('Rails', ', '.join(f'{net} at {level(*value)}' for net, value in c['rails'].items())),
        ('Driven', ', '.join(f'{pin} {state}' for pin, state in c['ports'].items() if state != 'released')),
        ('Released (high impedance)', ', '.join(pin for pin, state in c['ports'].items() if state == 'released')),
        ('Switched', ', '.join(f'{ref} {state}' for ref, state in c['states'].items())),
        ('Conditions', ', '.join(f'{name} {value}' for name, value in c.get('conditions', {}).items())),
        ('Assumed, not shown by hardware', '; '.join(f'{kind}: {text}' for kind, text in c['assumptions'])),
    ]
    return [f'{label}: {text}' for label, text in said if text]


def _node(graph, node, rows):
    """A voltage line: the hull of what the rows naming the node solved, if each of them is established."""
    spans = [r['evidence']['checks'][0].get('solved', {}).get('volts', {}).get(node) for r in rows]
    missing = next(filter(None, (_missing(r) for r in rows)), None)
    if missing is None and None in spans:
        missing = next(r['reason'] for r, span in zip(rows, spans) if span is None)
    if missing is not None:
        return _line(graph, node, rows, missing=missing)
    return _line(graph, node, rows, expected=_span([v for span in spans for v in span]), basis=_basis(rows))


def _quantity(graph, r):
    """A line for an expectation that is not one node's voltage (a current, a state, a time): its own figure."""
    check = r['evidence']['checks'][0]
    node = check.get('node') or check.get('net')
    part = None if node else check.get('ref') or r['evidence']['expected'].get('ref')
    figure, missing = check.get('value'), _missing(r)
    if missing is None and figure in (None, '', 'not solved'):
        missing = r['reason']
    if missing is not None:
        return _line(graph, node or part, [r], missing=missing, part=part is not None)
    what = r['evidence']['expectation']
    expected = figure if figure == what else f'{what} {figure}'
    return _line(graph, node or part, [r], expected=expected, basis=_basis([r]), part=part is not None)


def _missing(r):
    """Why a row's figures are not established, or None: an unverified row, or a part it names whose pad or
    electrical claim is not verified (what the solve rests on)."""
    if r['status'] == 'unverified':
        return r['reason']
    for part in r['evidence'].get('devices', {}).values():
        for claim in ('pads', 'electrical'):
            state = part['claims'].get(claim, 'verified')
            if state != 'verified':
                return state
    return None


def _basis(rows):
    failing = [r['id'] for r in rows if r['status'] == 'fail']
    options = sorted({name for r in rows for name in r['evidence'].get('options', {})})
    return (
        'solved'
        + (f' in the worst of build options {", ".join(options)}' if len(options) > 1 else '')
        + (f'; fails: {", ".join(failing)}' if failing else '')
    )


def _line(graph, node, rows, *, expected=None, basis='not established', missing=None, part=False):
    return dict(
        node=node,
        probe=_probes(graph, node, part),
        expected=expected,
        basis=basis,
        missing=missing,
        backs=[r['id'] for r in rows],
        measured='',
    )


def _span(values):
    return dict(low=round(min(values), 6), high=round(max(values), 6), unit='V')


# ---- Part 3: where to probe ----


def _probes(graph, node, part=False):
    """Up to two pads on a node by RULES['probe']; of a part (part=True), its pads."""
    if graph is None or node is None:
        return []
    if part:
        pads = graph.parts.get(node, {}).get('pads', {})
        return [f'{node}.{pad}' for pad in sorted(pads, key=_natural)]

    def tier(ref):
        device = graph.devices.get(ref)
        if device is not None and device.kind == 'connector':
            return 0 if len(device.roles) == 1 else 1
        return 2 if len(graph.parts[ref]['pads']) == 2 else 3

    chosen = {}
    for ref, pad in sorted(graph.pads_on(node), key=lambda p: (tier(p[0]), _natural(p[0]), _natural(p[1]))):
        if len(chosen) < 2:
            chosen.setdefault(ref, f'{ref}.{pad}')
    return list(chosen.values())


def _natural(text):
    return [(0, int(s), '') if s.isdigit() else (1, 0, s) for s in re.split(r'(\d+)', str(text)) if s]


# ---- Part 4: the sheet for a reader ----


def markdown(sheet: Report) -> str:
    """The bench sheet: identity, rules, what must not be powered, a section per mode, the checklist."""
    several = len(sheet['subjects']) > 1
    out = _head(sheet) + _blocking(sheet, several)
    if not sheet['modes']:
        out += ['', '## Operating modes', '', NO_MODES]
    for k, mode in enumerate(sheet['modes'], 1):
        out += _mode_section(k, mode, several)
    out += ['', '## To establish on the bench', '']
    out += [
        f'- [ ] `{item["id"]}`' + (f' ({item["subject"]})' if several else '') + f', {item["cls"]}: {item["reason"]}'
        for item in sheet['establish']
    ] or ['Nothing: no row is unverified.']
    return '\n'.join(out) + '\n'


def _head(sheet):
    runtime = sheet['runtime']
    return [
        f'# First power-on: {sheet["name"]}',
        '',
        f'pcbdc {runtime["pcbdc_version"]} ({(runtime["revision"] or "no revision")[:12]}{_checkout(runtime)}), '
        f'Python {runtime["python"].split()[0]}, {runtime["platform"]}. '
        + ''.join(
            f'Board {b["name"]}{" variant " + b["variant"] if b["variant"] else ""}: {b["stage"]} netlist sha256 '
            f'{b["netlist_sha256"][:12]}. '
            for b in sheet['boards']
        ).rstrip(),
        '',
        'Generated from the circuit report; it judges nothing itself. Write each reading in "Measured".',
        '',
        *(f'- {name.capitalize()}: {text}' for name, text in sheet['rules'].items()),
    ]


def _blocking(sheet, several):
    out = ['', '## Do not power before resolving', '']
    return out + (
        [
            f'- `{item["id"]}`' + (f' ({item["subject"]})' if several else '') + f', {item["cls"]}: {item["reason"]}'
            for item in sheet['blocking']
        ]
        or ['None: no row fails.']
    )


def _mode_section(k, mode, several):
    title = f'## {k}. Mode {mode["mode"]}' + (f' ({mode["subject"]})' if several else '')
    out = ['', title, '']
    out += [mode['reason'], ''] if mode['reason'] else []
    out += [f'- {line}' for line in mode['setup']] + ['']
    return out + _table(
        ('Node', 'Probe', 'Expected', 'Basis', 'Backs', 'Measured'),
        [
            (
                f'`{line["node"]}`' if line['node'] else '-',
                ', '.join(line['probe']) or 'not known',
                _expected(line),
                line['basis'],
                ', '.join(f'`{i}`' for i in line['backs']) or '-',
                line['measured'],
            )
            for line in mode['measurements']
        ],
    )


def _expected(line):
    if line['missing'] is not None:
        return f'not established: measure and record ({line["missing"]})'
    if isinstance(line['expected'], dict):
        span = line['expected']
        low, high = _v(span['low']), _v(span['high'])
        return f'{low} {span["unit"]}' if low == high else f'{low} to {high} {span["unit"]}'
    return line['expected'] if line['expected'] is not None else '-'


def _v(value):
    return f'{value:.3f}'.rstrip('0').rstrip('.')
