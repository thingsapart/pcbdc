# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The circuit report: every circuit row of one or more boards and of further row sources (a system), the wiring
each board was evaluated on, the part data the rows rest on and what blocks.

    data = collect(board)                      # plain data, schema pcbdc-circuit-report/1
    text = markdown(data)                      # the same for a reader
    write([*pair.boards(), unit, pair], 'reports', name='pair')     # NAME-circuit.json and NAME-circuit.md

    python -m pcbdc.circuit BOARD [--variant V] [--design PATH] [--selections] [-o DIRECTORY]

A subject is a Board, evaluated here in every population variant, or a row source: anything with .name and
.findings() (Rows wraps plain rows). Features add their own sections with spec.report_section.

Rows exist only for what was declared, so the report also says how much of each board the checks look at: the
coverage inventory, computed from the netlist and the declarations alone. It is no row and blocks nothing.

    lines = coverage(board)                    # [{area, what, covered, total, status, missing, remedy}]
    headline(lines)                            # 'models 12/15, evidence 3/4, used 3/4, supplies 3/5, modes 0 (unchecked)'

Parts
  1. The report as data: write, collect, Rows
  2. Coverage: what the circuit checks look at (coverage, headline, coverage_line, unchecked)
  3. The report for a reader: markdown, section by section (MARKDOWN)
  4. Rows of one board; the identity of this checkout; tables and sentences
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeAlias

from pcbdc.project import digest, machine_profile, pcbdc_version
from pcbdc.board import Board, DesignError
from pcbdc.circuit import evaluate, findings, merge, netlists
from pcbdc.circuit.contracts import gaps
from pcbdc.circuit.graph import Graph
from pcbdc.circuit.options import compare
from pcbdc.circuit.options import substitute as substitution
from pcbdc.circuit.scenarios import POWER_STATES, bypasses, outside_pins, pin_checks
from pcbdc.circuit.scenarios import ROW as SCENARIOS
from pcbdc.circuit.spec import CONTRACTS, REPORT_SECTIONS, declared
from pcbdc.project import ENGINE_ROOT

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.circuit.devices import Device
    from pcbdc.circuit.graph import Netlist
    from pcbdc.circuit.options import Substitution
    from pcbdc.functions import Part
    from pcbdc.project import Project


class RowSource(Protocol):
    """What a circuit report takes besides a Board: a name and its rows (Rows, a system)."""

    name: str

    def findings(self) -> list[Report]: ...


Subject: TypeAlias = 'Board | RowSource'  # one subject of a circuit report

SCHEMA = 'pcbdc-circuit-report/1'
_ORDER = dict(fail=0, unverified=1)


# ---- Part 1: the report as data ----


def write(subjects: Subject | Sequence[Subject], directory: str | Path, **options: Any) -> Report:
    """collect(subjects, **options), stored as NAME-circuit.json and NAME-circuit.md in the directory. Returns the data."""
    data = collect(subjects, **options)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f'{data["name"]}-circuit.json').write_text(json.dumps(data, indent=1) + '\n')
    (directory / f'{data["name"]}-circuit.md').write_text(markdown(data))
    return data


def collect(
    subjects: Subject | Sequence[Subject],
    *,
    name: str | None = None,
    variant: str | None = None,
    selections: Report | None = None,
    designs: Mapping[str, Report | str | Path] | None = None,
    project: Project | None = None,
    substitute: Mapping[str, Part] | Substitution | None = None,
) -> Report:
    """The circuit report of Boards and of further row sources as one JSON value (schema pcbdc-circuit-report/1).

    subjects: one or several. A Board (with any overlay applied) is evaluated here, in each population variant or
    in `variant`; anything else has .name and .findings() (Rows wraps plain rows; a system brings its own), and
    its rows may carry cls and text. designs: {board name: compiled or routed design: the dict, its design.json
    or its bundle directory}: that board is evaluated on the design's wiring (Netlist.with_wiring), and the
    report says so. selections: the project's selection database, which then decides the fitted identities.
    project: a Project whose source hashes are recorded. Every registered report section is asked for each
    subject and kept as {section: {subject name: value}}. substitute: {REF: part} (options.substitute): the report is of the
    boards and systems with those parts fitted, and `substitution` holds the parts and the rows that changed
    (options.compare) against the same subjects as fitted.
    """
    subjects = list(subjects) if isinstance(subjects, (list, tuple)) else [subjects]
    data = dict(
        schema=SCHEMA,
        name=name or subjects[0].name,
        subjects=[subject.name for subject in subjects],
        runtime=_runtime(),
        inputs=dict(boards=[]),
        summary={},
        contracts=[],
        devices={},
        gaps=[],
        conflicts=[],
        coverage={},
    )
    if (
        len(set(data['subjects'])) != len(subjects)
        or set(data) & set(REPORT_SECTIONS)
        or set(designs or {}) - set(data['subjects'])
    ):
        raise DesignError(
            'A circuit report needs subjects with different names, a design only for a board among them '
            'and sections named unlike its own parts'
        )
    change, baseline = substitution(substitute), []
    for subject in subjects:
        if isinstance(subject, Board):
            design = (designs or {}).get(subject.name)
            rows, inputs, devices, lists = _board(subject, variant, selections, design, change)
            data['inputs']['boards'] += inputs
            data['coverage'][subject.name] = _coverage(lists, subject.intent, rows, _plane_nets(subject))
            baseline += (
                [dict(row, subject=subject.name) for row in _board(subject, variant, selections, design)[0]]
                if change
                else []
            )
        else:
            baseline += [dict(row, subject=subject.name) for row in _rows(subject)] if change else []
            subject = change(subject) if change else subject
            rows = _rows(subject)
            devices = {ref: seen for row in rows for ref, seen in row['evidence'].get('devices', {}).items()}
        data['contracts'] += [dict(row, subject=subject.name) for row in rows]
        data['gaps'] += [dict(gap, subject=subject.name) for gap in gaps(rows)]
        if devices:
            data['devices'][subject.name] = devices
        for section, make in REPORT_SECTIONS.items():
            value = make(subject, rows)
            if value is not None:
                data.setdefault(section, {})[subject.name] = value
    rows, several = data['contracts'], len(subjects) > 1
    data['conflicts'] = [
        {k: row[k] for k in ('subject', 'id', 'cls', 'reason')} for row in rows if row['status'] == 'fail'
    ]
    data['summary'] = dict(
        **{status: sum(row['status'] == status for row in rows) for status in ('pass', 'fail', 'unverified')},
        blocking=[
            f'{row["subject"]}/{row["id"]}' if several else row['id']
            for row in rows
            if row['cls'] == 'hard' and row['status'] != 'pass'
        ],
    )
    if project is not None:
        data['inputs']['sources'] = project.sources()
    if selections is not None:
        data['inputs']['selections_sha256'] = digest(selections)
    if change:
        change.check(None)
        data['substitution'] = dict(parts=change.record(), changes=compare(baseline, rows), compared=len(baseline))
    return data


class Rows:
    """A row source that is not a Board: a name and rows {id, status, reason, evidence}, each with cls (default
    hard) and text if it has them. Anything else with .name and .findings() serves as well (a system)."""

    def __init__(self, name: str, rows: Iterable[Report]) -> None:
        self.name, self.rows = name, list(rows)

    def findings(self) -> list[Report]:
        return self.rows


# ---- Part 2: coverage: what the circuit checks look at ----
# A part carries current unless all its pads are on one node (Graph.inert). A stated model is any device model but
# the plain one of a two-pad resistor, capacitor or link (symmetric, no properties, no evidence): its value is the
# part's value and it has nothing to review. Status: covered, partial, unchecked (nothing covered) or none (nothing
# to cover); a board with modelled parts and no mode has its modes unchecked.

AREAS = dict(
    models='parts that carry current and have a device model',
    evidence='stated device models whose evidence for the fitted part is reviewed',
    used='stated device models that some row rests on',
    supplies='nets on a supply port of a modelled part that a power contract, a bypass need or a mode rail names',
    modes='operating modes declared, of which some row was decided',
    analyses='declared analysis expectations with a stored simulation verdict',
    needs='stated device models that state datasheet needs (informational)',
    critical_nets='nets on a switch, feedback or crystal pad of a device model with a net class (Board.net_class)',
    backfeed='rails something outside can drive (a power source, a connector contact) checked for a path into each '
    'other power source (no_path RAIL SOURCE)',
    signal_paths='series parts that split a declared pair or a classified signal net, with a path measured through them '
    '(Board.signal_path)',
    exposed='pins of ICs that a connector contact reaches, directly or through resistors, diodes and switches, with an '
    'answer in every scenario (circuit.scenarios)',
    source_states='what a power source can do to the board (absent, reversed, surge) and the board without supply, stated '
    'in the scenarios',
    bypasses='parts on an input net ahead of its reverse-polarity protection, with the IC pins behind them answered for a '
    'reversed source',
    clamps='clamps with a rating check (clamp_rating) that names a pin they protect, or that a scenario relies on',
    ground_pads='ground pads of ICs on a net with a plane, with a check of the vias and copper to it (Board.plane_path)',
)
REMEDIES = dict(
    models='give each a device model: Part(device=...) in the part library, or board.device(REF, ...)',
    evidence="review the model against the fitted part's datasheet (Evidence(reviewed=...)) and declare its MPN",
    used='declare a contract, a mode expectation or a datasheet need that names the part',
    supplies='declare decoupled(device=...) or a supply contract, a bypass need of the part, or a mode with the rail',
    modes='declare board.circuit.mode(...) with its rails and an expectation; unverified rows say what it lacks',
    analyses='run `pcbdc sim BOARD` to store a verdict',
    needs="state what the part's datasheet asks for: Device.needing(bypass(...), ...)",
    critical_nets="classify each with board.net_class(net, kind, ...) and the limits of the part's layout section",
    backfeed='declare board.expect.no_path(RAIL, SOURCE, via_rails=True, off=...) in the state where SOURCE is '
    'unplugged; an unverified row names the model that has to state body_diode=',
    signal_paths='declare board.signal_path(NAME, DRIVER, RECEIVER, through=[...], source_within_mm= or sink_within_mm=)',
    exposed='declare board.circuit.scenarios() with outside(CONTACT, ...) for every contact and supplies(...); the row '
    'circuit:scenarios says which limit or contact is missing. A levels(v_max=) does not count: its volts are typed in',
    source_states='state it: s.outside(CONTACT, NAME, absent=None, reversed=volts, surge=volts, ...), or say in cannot={state: '
    "why} that it does not happen; s.supplies('off')",
    bypasses='move the part behind the protection, or state reversed= for the source and the limits of the pins behind it',
    clamps='name the pins in clamp_rating(..., protects=[...]): without them only the stand-off voltage is compared',
    ground_pads='declare board.plane_path(PINS, min_vias=, min_width_mm=, reason=) with the numbers of the layout section',
)

# The pads whose nets need a net class, by device kind and role: what the copper of the net does there.
SIGNAL_KINDS = ('diff_pair', 'clock', 'analog', 'sense', 'signal')  # net classes whose nets a series part may continue
CRITICAL_ROLES = dict(switching_supply=dict(sw='switch_node', fb='feedback'), crystal=dict(a='crystal', b='crystal'))


def coverage(
    board: Board,
    rows: Sequence[Report] | None = None,
    *,
    variant: str | None = None,
    selections: Report | None = None,
) -> list[Report]:
    """The coverage inventory of a board: one line per area (AREAS) {area, what, covered, total, status, missing:
    [names], remedy}, and informational=True on a line that is no gap when it is short (needs). rows: the board's
    circuit rows when the caller has them (they are evaluated here otherwise). Nothing here is a requirement."""
    lists = netlists(board, variant=variant, selections=selections)
    rows = findings(board, variant=variant, selections=selections) if rows is None else rows
    return _coverage(lists, board.intent, rows, _plane_nets(board))


def headline(lines: Sequence[Report]) -> str:
    """The coverage in one line: 'models 12/15, evidence 3/4, supplies 3/5, modes 0 (unchecked)'. Areas with nothing
    to cover and informational ones are left out."""
    shown = [line for line in lines if line['status'] != 'none' and not line.get('informational')]
    return (
        ', '.join(
            f'{line["area"]} '
            + (f'{line["covered"]}/{line["total"]}' if line['total'] else '0')
            + (' (unchecked)' if line['status'] == 'unchecked' else '')
            for line in shown
        )
        or 'nothing to cover'
    )


def coverage_line(board: Board, lines: Sequence[Report]) -> str:
    """The line `pcbdc check` prints per board: 'circuit coverage: HEADLINE', or 'circuit not checked: ...' when the
    board declares nothing that has rows while some of its parts carry current."""
    models = next(line for line in lines if line['area'] == 'models')
    if declared(board.intent) or not models['total']:
        return f'circuit coverage: {headline(lines)}'
    return (
        f'circuit not checked: no circuit declarations; {_count(models["total"], "part")} carrying current, '
        f'{models["covered"]} with a device model'
    )


def unchecked(lines: Sequence[Report]) -> list[str]:
    """The areas of which nothing is checked, informational ones left out."""
    return [line['area'] for line in lines if line['status'] == 'unchecked' and not line.get('informational')]


def _coverage(
    lists: Sequence[Netlist], intent: Mapping[str, Any], rows: Sequence[Report], planes: Collection[str]
) -> list[Report]:
    parts = _current_carrying(lists)
    modelled = {ref: device for ref, (_, device) in parts.items() if device}
    stated = {ref: device for ref, device in modelled.items() if not _plain(device)}
    supplies = {ref: _supply_nets(parts[ref][0], device) for ref, device in modelled.items()}
    modes = dict.fromkeys(item['mode']['name'] for item in intent.get('circuit_modes', ()))
    analyses = dict.fromkeys(item['id'] for item in intent.get('circuit_analyses', ()))
    outside = _Outside(lists, intent, rows)
    return [
        _line('models', parts, modelled),
        _line('evidence', stated, {ref for ref, d in stated.items() if _reviewed(d, parts[ref][0]['fitted'])}),
        _line('used', stated, {ref for row in rows for ref in row['evidence'].get('devices', {})}),
        _line(
            'supplies',
            sorted({net for nets in supplies.values() for net in nets}),
            _named_nets(intent, parts, supplies),
        ),
        _line(
            'modes',
            modes,
            {
                row['evidence']['mode']
                for row in rows
                if 'conditions' in row['evidence'] and row['status'] != 'unverified'
            },
            empty='unchecked' if modelled else 'none',
        ),
        _line('analyses', analyses, {row['id'] for row in rows if row['id'] in analyses and not _unsimulated(row)}),
        _line('needs', stated, {ref for ref, device in stated.items() if device.needs}, informational=True),
        _line('critical_nets', _critical_nets(lists, modelled, parts), _classified(intent)),
        _line('backfeed', _backfeed_pairs(lists, intent, modelled, parts), _no_paths(intent)),
        _line('signal_paths', *_split_signals(lists, intent, modelled, parts)),
        _line('exposed', outside.pins, outside.answered),
        _line('source_states', *outside.source_states(intent)),
        _line('bypasses', *outside.bypasses(intent)),
        _line('clamps', *outside.clamps(intent)),
        _line(
            'ground_pads',
            _ground_pads(modelled, parts, planes),
            {item['pin'] for item in intent.get('plane_paths', ())},
        ),
    ]


def _line(area, total, covered, *, empty='none', informational=False):
    """One coverage line: total and covered are the names (refs, nets, modes, row ids) in the area and those covered."""
    missing = [name for name in total if name not in covered]
    count = len(total) - len(missing)
    status = empty if not total else 'covered' if not missing else 'unchecked' if not count else 'partial'
    return dict(
        area=area,
        what=AREAS[area],
        covered=count,
        total=len(total),
        status=status,
        missing=missing,
        remedy='' if status in ('covered', 'none') else REMEDIES[area],
        **(dict(informational=True) if informational else {}),
    )


def _current_carrying(lists):
    """{ref: (part as the graph holds it, device or None)} of the parts fitted in some variant whose pads are on more
    than one node."""
    found = {}
    for netlist in lists:
        graph = Graph(netlist)
        for ref, part in graph.parts.items():
            if ref not in found and part['populated'] and not graph.inert(ref):
                found[ref] = (dict(part, private=[node for node in part['pads'].values() if node in graph.private]),
                              graph.devices.get(ref))  # fmt: skip
    return found


def _backfeed_pairs(lists, intent, modelled, parts):
    """'RAIL->SOURCE' for each supply rail something outside the board can drive (the net of a power source, or a
    rail on a contact of a connector model) and each power source's net other than it."""
    supply = {net for netlist in lists for net, kind in netlist.rails.items() if kind != 'ground'}
    sources = []
    for item in intent.get('power', {}).get('sources', ()):
        ref, _, pad = item['pin'].rpartition('.')
        net = parts[ref][0]['pads'].get(pad) if ref in parts else None
        if net is not None and net not in sources:
            sources.append(net)
    driven = list(sources)
    for ref, device in modelled.items():
        for member in device.members().values():
            for pads in member.roles.values() if member.kind == 'connector' else ():
                for pad in (pads,) if isinstance(pads, (str, int)) else pads:
                    net = parts[ref][0]['pads'].get(str(pad))
                    if net in supply and net not in driven:
                        driven.append(net)
    return [f'{rail}->{source}' for source in sources for rail in driven if rail != source]


def _no_paths(intent):
    return {
        f'{item["params"]["a"]}->{item["params"]["b"]}'
        for item in intent.get('circuit_contracts', ())
        if item['contract'] == 'no_path'
    }


def _split_signals(lists, intent, modelled, parts):
    """(all, covered) 'NET-REF-NET' of each resistor, capacitor or link that joins a net of a declared pair, or of a
    net class of a signal (SIGNAL_KINDS), to another net that is no rail; covered by a signal path through the part."""
    rails = {net for netlist in lists for net in netlist.rails}
    signals = [net for pair in intent.get('diff_pairs', ()) for net in (pair['a'], pair['b'])]
    signals += [item['net'] for item in intent.get('critical_nets', ()) if item['kind'] in SIGNAL_KINDS]
    through = {ref for item in intent.get('signal_paths', ()) for ref in item['through']}
    found = {}
    for ref, device in modelled.items():
        nodes = list(dict.fromkeys(parts[ref][0]['pads'].values()))
        if device.kind not in ('resistor', 'capacitor', 'link') or len(nodes) != 2:
            continue
        if set(nodes) & {*rails, *parts[ref][0]['private']} or not set(nodes) & set(signals):
            continue
        near, far = nodes if nodes[0] in signals else nodes[::-1]
        found[f'{near}-{ref}-{far}'] = ref in through
    return list(found), {name for name, covered in found.items() if covered}


class _Outside:
    """What the declared scenarios answer about the world outside, against what the netlists show it can reach."""

    def __init__(self, lists, intent, rows):
        self.graphs = [Graph(netlist) for netlist in lists]
        declared = [item['scenarios'] for item in intent.get('circuit_scenarios', ())]
        self.sources = [source for data in declared for source in data['sources']]
        self.boards = {state for data in declared for state in data['boards']}
        made = {net for data in declared for rails in data['boards'].values() for net in rails or ()}
        made -= {self._net(contact) for source in self.sources for contact in source['contacts']}
        self.pins = sorted({pin for graph in self.graphs for pin in outside_pins(graph, made)})
        self.answered = {check['port'] for check in pin_checks(rows) if check['answered']}
        self.relied = {
            ref for r in rows if r['id'] == SCENARIOS for c in r['evidence']['checks'] for ref in c.get('clamps', ())
        }

    def _net(self, pin):
        return next((end['node'] for end in (graph.pin(pin) for graph in self.graphs) if end.get('node')), None)

    def _states(self, net):
        """The states stated for a net: those with a voltage, and those with a reason why they do not happen."""
        at = [s for s in self.sources if net in {self._net(contact) for contact in s['contacts']}]
        return {state for s in at for state in s['states']}, {state for s in at for state in s['cannot']}

    def source_states(self, intent):
        total, covered = [], set()
        for source in intent.get('power', {}).get('sources', ()):
            stated, excluded = self._states(self._net(source['pin']))
            names = [f'{source["name"]}:{state}' for state in POWER_STATES]
            total += names
            covered |= {name for name, state in zip(names, POWER_STATES) if state in stated | excluded}
        return [*total, *(['board:off'] if total else [])], covered | ({'board:off'} if 'off' in self.boards else set())

    def bypasses(self, intent):
        found = {}
        for item in intent.get('circuit_contracts', ()):
            if item['contract'] != 'reverse_polarity':
                continue
            net = item['params']['input']
            stated, excluded = self._states(net)
            for graph in self.graphs:
                for ref, pins in bypasses(graph, net, item['params']['device']).items():
                    plain = pins or (graph.devices.get(ref) and graph.devices[ref].kind in ('resistor', 'capacitor')
                                     and not graph.devices[ref].props.get('polarised'))  # fmt: skip
                    judged = 'reversed' in excluded or 'reversed' in stated and set(pins) <= self.answered
                    found[f'{net}-{ref}'] = bool(plain and judged)
        return list(found), {name for name, covered in found.items() if covered}

    def clamps(self, intent):
        items = [i['params'] for i in intent.get('circuit_contracts', ()) if i['contract'] == 'clamp_rating']
        return [p['device'] for p in items], {
            p['device'] for p in items if p.get('protects') or p['device'] in self.relied
        }


def _plane_nets(board):
    return {plane['net'] for plane in board.physical['planes']}


def _ground_pads(modelled, parts, planes):
    """'REF.PAD' of each pad on a ground port of an IC (a model with ports) whose net has a plane."""
    return list(dict.fromkeys(
        f'{ref}.{pad}'
        for ref, device in modelled.items()
        for member in device.members().values()
        for name, port in member.props.get('ports', {}).items()
        if port.get('character') == 'ground'
        for pad in member.roles.get(name, ())
        if parts[ref][0]['pads'].get(pad) in planes
    ))  # fmt: skip


def _classified(intent):
    return {item['net'] for item in intent.get('critical_nets', ())}


def _critical_nets(lists, modelled, parts):
    """The nets on a pad whose role makes its copper matter (CRITICAL_ROLES, and the feedback port of a regulator),
    rails and part-private nodes left out: a fixed regulator's feedback on its output is the rail's business."""
    rails = {net for netlist in lists for net in netlist.rails}
    found = []
    for ref, device in modelled.items():
        part = parts[ref][0]
        for member in device.members().values():
            roles = dict(CRITICAL_ROLES.get(member.kind, {}))
            if member.kind == 'regulator':
                roles[member.props['feedback']] = 'feedback'
            for role in roles:
                for pad in member.roles.get(role, ()):
                    node = part['pads'].get(pad)
                    if node is not None and node not in rails and node not in part['private'] and node not in found:
                        found.append(node)
    return found


def _plain(device: Device) -> bool:
    return device.symmetric and not device.props and device.evidence is None


def _reviewed(device: Device, fitted: Mapping[str, Any] | None) -> bool:
    entry = device.evidence and fitted and device.evidence.entry(fitted)
    return bool(entry and entry.reviewed)


def _supply_nets(part, device):
    """The nets the supply ports of a device's model sit on (the port character 'supply'; pads not on a net left out)."""
    nodes = {
        part['pads'].get(pad)
        for member in device.members().values()
        for name, port in member.props.get('ports', {}).items()
        if port.get('character') == 'supply'
        for pad in member.roles.get(name, ())
    }
    return nodes - {None, *part['private']}


def _named_nets(intent, parts, supplies):
    """The nets a power-family contract names (directly, or as the supply ports of a part it names), the pins of a
    bypass need sit on, or a mode gives a rail."""
    found = set()
    for item in intent.get('circuit_contracts', ()):
        spec = CONTRACTS.get(item['contract'])
        for name, param in spec.params.items() if spec and spec.family == 'power' else ():
            value = item['params'].get(name)
            for one in value if isinstance(value, (list, tuple)) else (value,):
                found |= {one} if param.kind == 'net' else supplies.get(one, set()) if param.kind == 'ref' else set()
    for item in intent.get('circuit_support', ()):
        for pin in (*item['pins'], item['to']) if item['what'] == 'bypass' else ():
            ref, _, pad = str(pin).rpartition('.')
            found.add(parts[ref][0]['pads'].get(pad) if ref in parts else None)
    for item in intent.get('circuit_modes', ()):
        found.update(item['mode']['rails'])
    return found


def _unsimulated(row):
    """An analysis row that stands for no verdict: the simulator never ran on this content."""
    checks = row['evidence'].get('checks') or [{}]
    return row['status'] == 'unverified' and checks[0].get('what') == 'simulation'


# ---- Part 3: the report for a reader ----


def markdown(data: Report) -> str:
    """The report for a reader: counts and what blocks, a what-if substitution and what it changes, the coverage
    of each board, the wiring each board was evaluated on, then one table per section (rows, gaps, conflicts, registered sections) and the details
    of every row that does not pass."""
    return '\n'.join(line for section in MARKDOWN for line in section(data)) + '\n'


def _several(data):
    return len(data['subjects']) > 1


def _ordered(data):
    """The rows, those that fail first, then the unverified ones."""
    return sorted(data['contracts'], key=lambda row: _ORDER.get(row['status'], 2))


def _head(data):
    summary, runtime = data['summary'], data['runtime']
    return [
        f'# Circuit report: {data["name"]}',
        '',
        f'pcbdc {runtime["pcbdc_version"]} ({(runtime["revision"] or "no revision")[:12]}{_checkout(runtime)}), Python {runtime["python"].split()[0]}, {runtime["platform"]}. '
        'Boards carry no revision of their own: the netlist digest identifies what was checked.',
        '',
        _not_checked(data)
        or f'**{summary["fail"]} fail, {summary["unverified"]} unverified, {summary["pass"]} pass.** '
        + (
            'Blocking (hard rows that do not pass): ' + ', '.join(f'`{i}`' for i in summary['blocking']) + '.'
            if summary['blocking']
            else 'No hard row blocks.'
        )
        + _unchecked_areas(data),
        '',
    ]


def _not_checked(data):
    """The headline of a report without a single row over boards whose parts carry current: nothing was checked."""
    lines = [line for found in data.get('coverage', {}).values() for line in found if line['area'] == 'models']
    carrying = sum(line['total'] for line in lines)
    if data['contracts'] or not carrying:
        return ''
    return (
        f'**Circuit not checked.** Nothing is declared, so no row was evaluated: {_count(carrying, "part")} '
        f'carrying current, {sum(line["covered"] for line in lines)} with a device model. See Coverage.'
    )


def _unchecked_areas(data):
    areas = dict.fromkeys(area for found in data.get('coverage', {}).values() for area in unchecked(found))
    return f' Unchecked: {", ".join(areas)} (see Coverage).' if areas else ''


def _coverage_table(data):
    """The coverage inventory of each board: what the rows look at, area by area. No row, blocks nothing."""
    if not data.get('coverage'):
        return []
    several = _several(data)
    shown = lambda names: ', '.join(names[:8]) + (f', … ({len(names)} in all)' if len(names) > 8 else '')
    out = [
        '## Coverage',
        '',
        'What the circuit checks look at, from the netlist and the declarations; an inventory, not rows. '
        '"unchecked": nothing in the area is checked.',
        '',
    ]
    return (
        out
        + _table(
            (*(('Of',) if several else ()), 'Area', 'Covered', 'Status', 'Not covered', 'To close'),
            [
                (
                    *((subject,) if several else ()),
                    f'{line["area"]}: {line["what"]}',
                    f'{line["covered"]}/{line["total"]}',
                    line['status'] if line['status'] != 'unchecked' else '**unchecked**',
                    shown(line['missing']) or '-',
                    line['remedy'] or '-',
                )
                for subject, lines in data['coverage'].items()
                for line in lines
                if line['status'] != 'none'
            ],
        )
        + ['']
    )


def _substitution(data):
    """The one-page answer to a what-if: which part replaces which, and every row whose status or figures change."""
    if 'substitution' not in data:
        return []
    found, several = data['substitution'], _several(data)
    out = [
        '## Substitution',
        '',
        'What if these parts were fitted; the rest of the report is of the boards with them.',
        '',
    ]
    out += _table(
        ('Key', 'Fitted', 'Footprint', 'Model'),
        [
            (
                f'`{key}`',
                ' '.join(filter(None, (part.get('mpn'), part.get('lcsc') and f'({part["lcsc"]})'))) or part['name'],
                part['footprint'] or f'not stated ({part["package"] or "no package"})',
                part['kind'],
            )
            for key, part in found['parts'].items()
        ],
    )
    state = lambda side: side['status'] + (f' ({side["figures"]})' if side['figures'] else '')
    out += [
        '',
        f'{len(found["changes"])} of {found["compared"]} rows change status or figures.'
        if found['changes']
        else f"No row of {found['compared']} changes status or figures; the parts' fit rows are new.",
        '',
    ]
    out += (
        _table(
            (*(('Of',) if several else ()), 'Row', 'Before', 'After', 'Reason'),
            [
                (
                    *((c['subject'],) if several else ()),
                    f'`{c["id"]}`',
                    state(c['before']),
                    state(c['after']) if c['after']['status'] == 'pass' else f'**{state(c["after"])}**',
                    _brief(c['reason']),
                )
                for c in found['changes']
            ],
        )
        if found['changes']
        else []
    )
    return out + ['']


def _wiring_table(data):
    return ['## Wiring', ''] + _table(
        ('Board', 'Variant', 'Evaluated on', 'Netlist sha256', 'Against the board source'),
        [
            (b['name'], b['variant'] or '-', _wiring(b)[0], b['netlist_sha256'][:12], _wiring(b)[1])
            for b in data['inputs']['boards']
        ],
    )


def _rows_table(data):
    several = _several(data)
    return ['', '## Contracts', ''] + _table(
        (*(('Of',) if several else ()), 'Status', 'Class', 'Row', 'Reason'),
        [
            (
                *((row['subject'],) if several else ()),
                row['status'] if row['status'] == 'pass' else f'**{row["status"]}**',
                row['cls'],
                f'`{row["id"]}`',
                _brief(row['reason']),
            )
            for row in _ordered(data)
        ],
    )


def _gaps_table(data):
    several = _several(data)
    return ['', '## Evidence gaps', ''] + (
        _table(
            ('Part', 'Claim', 'Gap', 'Affects'),
            [
                (
                    f'{gap["subject"]}/{gap["ref"]}' if several else gap['ref'],
                    gap['claim'] or '-',
                    gap['reason'],
                    ', '.join(f'`{i}`' for i in gap['affects']),
                )
                for gap in data['gaps']
            ],
        )
        if data['gaps']
        else ['None: no row rests on unverified part data.']
    )


def _conflicts_table(data):
    several = _several(data)
    return ['', '## Conflicts', ''] + (
        _table(
            ('Row', 'Class', 'Reason'),
            [
                (f'`{c["subject"]}/{c["id"]}`' if several else f'`{c["id"]}`', c['cls'], c['reason'])
                for c in data['conflicts']
            ],
        )
        if data['conflicts']
        else ['None: no row fails.']
    )


def _registered(data):
    """One section per registered report section and subject: a list of flat dicts as a table, else as JSON."""
    out = []
    for section in REPORT_SECTIONS:
        for subject, value in data.get(section, {}).items():
            out += ['', f'## {section}' + (f': {subject}' if _several(data) else ''), '']
            flat = isinstance(value, list) and value and all(isinstance(item, dict) for item in value)
            out += (
                _table(tuple(value[0]), [[item.get(key, '') for key in value[0]] for item in value])
                if flat
                else ['```json', json.dumps(value, indent=1), '```']
            )
    return out


def _details(data):
    """Every row that does not pass: its full reason, its checks and the parts with their fitted identity and model."""
    open_ = [row for row in _ordered(data) if row['status'] != 'pass']
    out = [
        '',
        '## Details',
        '',
        'Rows that pass are in the JSON report with their evidence.'
        if not open_
        else 'Every row that does not pass; rows that pass are in the JSON report with their evidence.',
    ]
    for row in open_:
        where = row['evidence'].get('netlist')
        facts = [
            f'**{row["status"]}** ({row["cls"]})',
            row['text'],
            row.get('source') and f'declared at {row["source"]}',
            where
            and f'netlist {where["stage"]}, variant {row["evidence"].get("variant") or "-"}, sha256 {where["sha256"][:12]}',
        ]
        out += [
            '',
            f'### `{row["id"]}`' + (f' ({row["subject"]})' if _several(data) else ''),
            '',
            ' · '.join(filter(None, facts)),
            '',
            row['reason'],
        ]
        checks, parts = row['evidence'].get('checks', ()), row['evidence'].get('devices', {})
        out += ['', 'Checks:', '', *(_check(check) for check in checks)] if checks else []
        out += ['', 'Parts:', '', *(_part(ref, part) for ref, part in parts.items())] if parts else []
    return out


def _part(ref, part):
    """One part a row names: what is fitted, what its model rests on and the state of its claims."""
    fitted, model = part['fitted'] or {}, part['model'] or {}
    identity = ' '.join(filter(None, (fitted.get('mpn'), fitted.get('lcsc') and f'({fitted["lcsc"]})')))
    basis = (
        f'model {model["kind"]}, '
        + (f'evidence {model["mpn"]}: {model["source"]}' if model.get('mpn') else 'no evidence')
        if model
        else 'no device model'
    )
    claims = ', '.join(
        f'{name} {"verified" if state == "verified" else "not verified"}' for name, state in part['claims'].items()
    )
    return f'- {ref} ({part["value"]}): {"fitted " + identity if identity else "no fitted part declared"}; {basis}' + (
        f'; {claims}' if claims else ''
    )


# The sections of the markdown report, in order: each is (data) -> lines.
MARKDOWN = [
    _head,
    _substitution,
    _coverage_table,
    _wiring_table,
    _rows_table,
    _gaps_table,
    _conflicts_table,
    _registered,
    _details,
]


# ---- Part 4: rows of one board; the identity of this checkout; tables and sentences ----


def _board(board, variant, selections, design, change=None):
    """(rows with cls, text and source; inputs entries, one per variant; devices; the netlists) of one board;
    change: a options.Substitution to evaluate it with."""
    lists = netlists(board, variant=variant, selections=selections, design=design, substitute=change)
    rows = merge(evaluate(netlist, board.intent) for netlist in lists) if declared(board.intent) or change else []
    stated = {r['id']: r for r in board.intent['requirements']}
    said = lambda row: (
        stated.get(row['id']) or dict(cls='hard', text=row['reason'].split('. ', 1)[0])
    )  # a substitution's fit
    rows = [
        dict(row, cls=said(row)['cls'], text=said(row)['text'], source=row['evidence'].get('source')) for row in rows
    ]
    inputs = []
    for netlist in lists:
        wiring = netlist.wiring or {}  # None: the board source's own pads
        design = {key: wiring[key] for key in ('semantic_hash', 'path', 'sha256') if key in wiring}
        inputs.append(
            dict(
                name=board.name,
                variant=netlist.variant,
                stage=netlist.stage,
                netlist_sha256=netlist.sha256,
                **(
                    dict(design=design, **{key: wiring[key] for key in ('only_board', 'only_design', 'moved')})
                    if wiring
                    else {}
                ),
            )
        )
    models, devices = lists[0].devices, {}
    for row in rows:
        for ref, seen in row['evidence'].get('devices', {}).items():
            model = models[ref].to_dict() if ref in models else dict(kind=None)
            devices.setdefault(ref, dict(model, value=seen['value'], fitted=seen['fitted'], claims=seen['claims']))
    return rows, inputs, devices, lists


def _rows(subject):
    return [dict(row, cls=row.get('cls', 'hard'), text=row.get('text', '')) for row in subject.findings()]


def _runtime():
    release = pcbdc_version()
    git = lambda *args: subprocess.run(
        ['git', '-C', str(ENGINE_ROOT), *args], capture_output=True, text=True, check=False
    )
    revision, status = git('rev-parse', 'HEAD'), git('status', '--porcelain', '--untracked-files=no')
    modified = len(status.stdout.splitlines()) if revision.returncode == status.returncode == 0 else None
    profile = machine_profile()
    return dict(
        pcbdc_version=release,
        revision=revision.stdout.strip() if revision.returncode == 0 else None,
        dirty=None if modified is None else modified > 0,
        modified=modified,
        python=profile['python'],
        platform=profile['platform'],
    )


def _checkout(runtime):
    """', clean' or ', dirty: 3 modified tracked files' of the pcbdc checkout; '' outside one."""
    count = runtime.get('modified')
    return (
        ''
        if count is None
        else ', clean'
        if not count
        else f', dirty: {count} modified tracked file{"s" * (count > 1)}'
    )


def _wiring(entry):
    """(evaluated on, differences) of one inputs entry."""
    design = entry.get('design')
    if design is None:
        return 'source netlist', '-'
    where = f'`{design["path"]}`, sha256 {design["sha256"][:12]}' if design.get('path') else 'compiled design'
    notes = [
        f'{label}: {", ".join(entry[key])}'
        for key, label in (('only_board', 'only in the board source'), ('only_design', 'only in the design'))
        if entry[key]
    ]
    if entry['moved']:
        shown = ', '.join(entry['moved'][:6]) + (', …' if len(entry['moved']) > 6 else '')
        notes.append(f'{len(entry["moved"])} pads on another net than in the source: {shown}')
    return f'{where} ({entry["stage"]}; semantic hash {(design["semantic_hash"] or "")[:12]})', '; '.join(
        notes
    ) or 'same parts and nets as the source'


def _check(check):
    about = ' '.join(str(check[key]) for key in ('ref', 'role', 'a', 'b') if check.get(key) is not None)
    said = check.get('reason') or check.get('note') or ''
    return f'- {check["status"]}: `{check["what"]}` {about}'.rstrip() + (f': {said}' if said else '')


def _table(head, rows):
    return [
        '| ' + ' | '.join(head) + ' |',
        '|' + '---|' * len(head),
        *('| ' + ' | '.join(_cell(c) for c in row) + ' |' for row in rows),
    ]


def _cell(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


def _count(number, word):
    return f'{number} {word}{"s" * (number != 1)}'


def _brief(reason, limit=150):
    """The first sentence of a reason, for a table."""
    first = reason.split('. ', 1)[0].rstrip('.')
    return first if len(first) <= limit else first[: limit - 1] + '…'
