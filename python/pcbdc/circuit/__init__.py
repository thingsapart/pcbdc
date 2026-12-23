# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Circuit intent checks: does the board do what its designer meant, at the level of parts and nets?

Three facts are stated independently of each other and compared, in pure Python, before placement and routing:

  part     which pad of the exact part fitted has which role (gate, anode, a named port), its limits and its
           height: a device model with cited evidence, in the part library or on the board
  wiring   which pad is on which net: the netlist of the board source, of a compiled or of a routed design
  intent   what the circuit must do: a contract, an operating mode, a height limit, an expectation across boards

No fact is derived from another. A contract never reads a device's own connections to learn the expected net, so
exchanging drain and source changes the wiring alone and the comparison fails.

Every result is a row {id, status, reason, evidence}. The status is pass, fail or unverified: a pad on the wrong net
fails whatever the evidence; correct wiring on part data nobody reviewed is unverified, and the reason names what to
supply or review. A hard row that does not pass blocks the board check.

    EV = Evidence('Maker', 'NFET-1', 'SOT-23', source='NFET-1 datasheet rev B: p.1 pinning', reviewed='A. Reviewer',
                  checked=('pads', 'electrical'))
    NFET = Part('NFET-1', 'Package_TO_SOT_SMD:SOT-23', (1, 2, 3), untyped=(1, 2, 3),
                device=nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), evidence=EV))                            # the part
    board.add(NFET, 'Q1', At(10, 10), 'main').pins(**{'1': n['EN_N'], '2': n['GND'], '3': n['LOAD_EN']})  # the wiring
    board.sourcing('Q1', manufacturer='Maker', mpn='NFET-1')                                  # what is fitted
    board.expect.open_drain_pulldown(device='Q1', control=n['EN_N'], output=n['LOAD_EN'], return_net=n['GND'])  # intent
    for row in board.circuit_report():                                                        # = findings(board)
        print(row['status'], row['id'], row['reason'])
    # pass circuit:open-drain-pulldown:Q1 6 checks hold
    # pass circuit:part-evidence No circuit check rests on unverified part data

The files, in the order to read them (documents: docs/circuit/):

  spec.py        what a board author writes (board.circuit, board.expect), and the registries behind it
  devices.py     the part fact: Evidence, Device, claim status; properties that depend on operating conditions
  kinds.py       the device kinds and their constructors: resistor, diode, nmos, ic, connector, ...
  graph.py       the wiring fact (Netlist) and the conduction graph with the primitives contracts are written in
  contracts.py   the row every check reports, and the contracts by family: switching, protection, passive, ...
  modes.py       operating modes: the conditions of one state of the circuit and what must hold in it
  solve.py       the DC operating point modes are checked on
  scenarios.py   what the world outside can do, and what every IC pin it reaches then sees
  filters.py     how long the resistors and capacitors at a pin keep it from following an event
  clearance.py   the height of parts against clearance regions
  system.py      several boards joined at mated contacts, expectations across them, control maps
  options.py     variants of a board: other parts fitted (what if), build options configured by hand
  analyses.py    transient and AC analyses on a mode, SPICE models as part facts, the verdicts pcbdc.sim stores
  support.py     what a part's datasheet asks for around it (needs), checked wherever the part is fitted
  report.py      the circuit report as JSON and markdown; __main__.py: python -m pcbdc.circuit
  testing.py     mutations and flips, for testing a board's declarations

Here: the entry points. findings() gives the rows of a Board or of a compiled design; the compiler records them and
the board check blocks on them.

Parts
  1. Rows of a board or of a compiled design: findings, netlists
  2. Rows on one netlist: evaluate, in_option, merge
  3. After pin swaps: refresh
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pcbdc.board import Board, Report
    from pcbdc.circuit.options import Substitution
    from pcbdc.functions import Part

# Every file of the package is imported here, so that what each registers is present. Evaluators and report
# sections register in this order, and rows and sections are reported in it.
from pcbdc.circuit.spec import EVALUATORS, declared
from pcbdc.circuit.devices import CLAIMS, Device, Evidence, array, behaviour, beta, claim, linear, table, tempco
from pcbdc.circuit.kinds import *
from pcbdc.circuit.graph import RANK, Element, Graph, Netlist, worst
from pcbdc.circuit.contracts import close, gaps, row
from pcbdc.circuit.modes import reading
from pcbdc.circuit import clearance, system, options, analyses, support, scenarios
from pcbdc.circuit.support import bypass, pull, series
from pcbdc.circuit.analyses import ideal, spice_model, with_model


# ---- Part 1: rows of a board or of a compiled design ----


def findings(
    subject: Board | Report,
    devices: Mapping[str, Device] | None = None,
    *,
    variant: str | None = None,
    dnp: Collection[str] = (),
    selections: Report | None = None,
    design: Report | str | Path | None = None,
    substitute: Mapping[str, Part] | Substitution | None = None,
) -> list[Report]:
    """Rows of the circuit declarations of a Board or of a compiled design (netlists, evaluate). A board with
    population variants is evaluated in each (or in `variant` only); per id the worst row counts. substitute:
    {REF: part}: the rows with those parts fitted, and one row per substitution on its fit (options.substitute)."""
    intent = json.loads(subject.get('intent_json') or '{}') if isinstance(subject, dict) else subject.intent
    if not declared(intent) and not substitute:
        return []
    change = options.substitute(substitute)
    rows = merge(
        evaluate(netlist, intent)
        for netlist in netlists(
            subject, devices, variant=variant, dnp=dnp, selections=selections, design=design, substitute=change
        )
    )
    return change.check(rows) if change else rows


def netlists(
    subject: Board | Report,
    devices: Mapping[str, Device] | None = None,
    *,
    variant: str | None = None,
    dnp: Collection[str] = (),
    selections: Report | None = None,
    design: Report | str | Path | None = None,
    substitute: Mapping[str, Part] | Substitution | None = None,
) -> list[Netlist]:
    """The netlists a Board or a compiled design is evaluated on: one per population variant, or `variant` only.
    A Board's carry the devices and rails it declares (Spec.netlist; devices: further ones); design: a compiled
    or routed design of the same board to take the wiring from, for declarations adopted after it was compiled.
    substitute: {REF: part} or an options.Substitution: other parts fitted there, what if."""
    change = options.substitute(substitute) or (lambda netlist: netlist)

    def build(name):
        if isinstance(subject, dict):
            return change(Netlist.from_design(subject, devices, variant=name, dnp=dnp, selections=selections))
        return change(subject.circuit.netlist(devices, variant=name, dnp=dnp, selections=selections, design=design))

    first = build(variant)
    return [first] if variant is not None or not first.variants else [build(name) for name in first.variants]


# ---- Part 2: rows on one netlist ----


def evaluate(netlist: Netlist, intent: Mapping[str, Any]) -> list[Report]:
    """Rows {id, status, reason, evidence} of the declarations in an intent, and of those the netlist brings
    (Netlist.declarations), on one netlist: those of every registered evaluator, then what the rows together say
    about part evidence (contracts.close). A board with build options is evaluated in each of them; per id the
    worst row of the options that are not forbidden counts (options.across)."""
    if netlist.option is None and options.configured(netlist, intent):
        return options.across(netlist, intent, in_option)
    return in_option(netlist, intent)


def in_option(netlist: Netlist, intent: Mapping[str, Any], only: Collection[str] = ()) -> list[Report]:
    """evaluate() on a netlist as it is, in one option (Netlist.option; None: as delivered): declarations scoped to
    other options are left out, except the ids in `only`."""
    graph = Graph(netlist)
    asked = {
        key: [
            item
            for item in (*intent.get(key, ()), *netlist.declarations.get(key, ()))
            if options.scoped(item, netlist.option) or item['id'] in only
        ]
        for key in EVALUATORS
    }
    return close(
        graph,
        [found for key, run in EVALUATORS.items() if asked[key] for found in run(graph, asked[key])],
        intent,
    )


def merge(evaluations: Iterable[Iterable[Report]]) -> list[Report]:
    """Per row id the worst row of several evaluations (one per population variant)."""
    worst_of = {}
    for found in (found for rows in evaluations for found in rows):
        if found['id'] not in worst_of or RANK[found['status']] > RANK[worst_of[found['id']]['status']]:
            worst_of[found['id']] = found
    return list(worst_of.values())


# ---- Part 3: after pin swaps ----


def follow_swaps(intent: Report, data: Report, follow: Mapping[int, int]) -> bool:
    """Before refresh() after pin swaps: make the circuit declarations follow the signals that moved. follow is
    {source pad index: destination pad index} (the net of the source pad now sits on the destination). Within one
    part, the pads of device roles (intent['circuit_devices']) and every 'REF.PAD' string of the declarations
    (circuit_contracts, circuit_modes, circuit_analyses) are renumbered, so a row written against the pin that
    carries a signal checks that signal on its new pad. The swap groups state that their pins are equivalent; a
    role whose port data differs between them is the board's to avoid. True when something changed."""
    pads, components = data['pads'], data['components']
    moved = {}
    for src, dest in follow.items():
        a, b = pads[src], pads[dest]
        if a['component'] == b['component'] and a['number'] != b['number']:
            moved.setdefault(components[a['component']]['reference'], {})[str(a['number'])] = str(b['number'])
    if not moved:
        return False
    changed = False
    for ref, device in intent.get('circuit_devices', {}).items():
        table = moved.get(ref)
        roles = device.get('roles') if table else None
        for role, role_pads in (roles or {}).items():
            renamed = (
                [table.get(str(p), str(p)) for p in role_pads]
                if isinstance(role_pads, list)
                else table.get(str(role_pads), str(role_pads))
            )
            if renamed != role_pads:
                roles[role], changed = renamed, True

    def walk(value):
        nonlocal changed
        if isinstance(value, str):
            ref, dot, pad = value.rpartition('.')
            if dot and pad in moved.get(ref, ()):
                changed = True
                return f'{ref}.{moved[ref][pad]}'
            return value
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {walk(k) if isinstance(k, str) else k: walk(v) for k, v in value.items()}
        return value

    for key in ('circuit_contracts', 'circuit_modes', 'circuit_analyses', 'circuit_support', 'circuit_scenarios'):
        if key in intent:
            intent[key] = walk(intent[key])
    return changed


def refresh(intent: Report, data: Report) -> bool:
    """After pin swaps: replace the circuit rows in intent['annotation_findings'] by rows evaluated on the
    pads of the compiled design `data`. True when a row changed."""
    fresh = {row['id']: row for row in findings(dict(data, intent_json=json.dumps(intent)))}
    rows = intent.get('annotation_findings', [])
    updated = [fresh.get(row['id'], row) for row in rows]
    if updated == rows:
        return False
    intent['annotation_findings'] = updated
    return True


# The report and the test helpers use the functions above.
from pcbdc.circuit import report, testing
