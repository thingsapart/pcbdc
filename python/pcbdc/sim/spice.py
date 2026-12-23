# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SPICE on the netlist: the declared analyses of a board (pcbdc.circuit.analyses) written as ngspice decks, run in a
child process, measured and judged into rows. Nothing here runs unless asked: `pcbdc sim BOARD` (feedback.main) or run().

    rows = run('latch_board')                    # every analysis, every corner; verdicts stored for compiling
    rows = run('latch_board', layout='out/latch_board/seed-1')    # the same on a routed board's copper (extract.py)
    operating_point(graph, mode, ['OUT'])        # the DC solution ngspice finds: the cross-check with solve.py
    solver = find()                              # Solver(way='library', path=.../libngspice.0.dylib) or None
    plan = Plan(graph, analysis)                 # the circuit of one analysis: aliases, parts, corners, gaps
    text = plan.deck(plan.corners()[0])          # one deck: plain text a reader recognises their circuit in

The steps of one analysis are STEPS below: plan the circuit, write a deck per corner, run each deck twice (as
declared and with a tighter step or tolerance), measure each expectation in every corner, judge. Results are cached
by content (deck text, solver identity, SETTINGS); a cached result is reused and the row says how many were. With a
layout the plan is extract.LayoutPlan: the parts sit at their pads and the copper between them is written too; its
rows have their own ids (<id>:layout:<board hash>), and the deck names the board's hash, so the cache keys follow it.

Parts
  1. Running a board's analyses: run, the simulator registered for pcbdc.circuit, operating_point
  2. The plan: what is simulated, under which names, at which corners, and what is missing
  3. Writing a deck
  4. Finding ngspice: the program, or the shared library KiCad ships
  5. Running a deck in a child process: the program (ngspice -b) or the library (ctypes), raw files
  6. Judging: corners, the numerics check, model evidence, the row (measuring and slack: feedback.py)
  7. The result cache
"""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from pcbdc.circuit.analyses import evidence, layout_of_run, model_of, simulating
from pcbdc.circuit.contracts import row
from pcbdc.circuit.devices import NOMINAL, resolve
from pcbdc.circuit.graph import settle, si
from pcbdc.circuit.spec import simulator
from pcbdc.project import cache_root
from pcbdc.sim.feedback import Measure, measure, slack_record

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.circuit.graph import Graph

ENVIRONMENT = 'PCBDC_NGSPICE'  # the ngspice program or libngspice to use, before any other
SETTINGS = dict(
    format=1,  # of the decks and results; raised when either changes meaning
    refine_step=10,  # the numerics check: the time step divided by this
    refine_points=4,  # the numerics check: points per decade multiplied by this
    reltol=1e-3,  # ngspice's relative tolerance as declared ...
    refine_reltol=1e-5,  # ... and in the numerics check
    share=0.25,  # a measurement may move by this share of its slack between the two runs
    limit_s=120,  # seconds one deck may take
    corners=41,  # decks per run at most: nominal, each spread at both ends, all low, all high
)
CONTACT = '.model SW_CONTACT SW(VT=0.5 VH=0.1 RON=1m ROFF=1G)'  # an ideal contact: switches, driven port levels
R_MIN = 1e-3  # ohms written for a 0 ohm part, a closed contact or a joined pad
STEPS = ('plan', 'decks', 'run twice', 'measure', 'judge')
_MODELLED = dict(diode='D', nmos='NMOS', pmos='PMOS', npn='NPN', pnp='PNP')  # kinds that need a model
_IGNORED = ('supply', 'ground', 'nc', 'contact')  # ports of a part without a model that take no part
_INPUTS = ('input', 'analog')
_PASSIVE = ('capacitor', 'resistor', 'link')  # kinds followed from an open rail


# ---- Part 1: running a board's analyses ----


def run(board: str, *, only: Iterable[str] | None = None, layout: Path | str | None = None) -> list[Report]:
    """Build a board of the active project, simulate its analyses (all, or those named in `only`) at every corner,
    store the verdicts and return the analysis rows. layout: a saved board (or a run seed directory): the same
    analyses evaluated on its copper instead, as layout rows (pcbdc.sim.extract), which are not stored."""
    from pcbdc.circuit import findings
    from pcbdc.project import Project

    project = Project.open()
    with project.activate():
        built = project.module(board).build()
        copper = None if layout is None else _read_layout(layout, built)
        with simulating(only, layout=copper):
            rows = findings(built)
    names = None if only is None else set(only)
    return [r for r in rows if 'analysis' in r['evidence'] and (names is None or r['evidence']['analysis'] in names)]


def _read_layout(layout, built):
    from pcbdc.sim.extract import read_layout

    return read_layout(layout, built.stackup.to_dict(), built.intent)


@simulator('spice')
def evaluate(graph: Graph, items: Sequence[Report]) -> list[Report]:
    """The rows of the items on one board's graph: per analysis, its plan, decks, runs and measurements."""
    by_analysis: dict[str, list[Report]] = {}
    for item in items:
        by_analysis.setdefault(item['analysis']['name'], []).append(item)
    rows, layout = [], layout_of_run()
    for chosen in by_analysis.values():
        rows += Analysis(graph, chosen, layout).rows()
    return rows


def operating_point(graph: Graph, mode: Mapping[str, Any], nodes: Sequence[str]) -> Report:
    """The DC operating point ngspice finds for nodes of a graph in a mode (the cross-check with
    pcbdc.circuit.solve): {volts {node: V}, gaps, notes}; volts is empty where the plan has gaps or no ngspice."""
    plan = Plan(graph, dict(name='op', kind='op', mode=mode, stimuli=[], impedances={}), nodes)
    solver = find()
    if plan.gaps or solver is None:
        return dict(volts={}, gaps=plan.gaps or [dict(reason=not_found())], notes=plan.notes)
    result, _ = cached_run(solver, plan.deck(Corner('nominal', {})), plan.saved())
    if not result['ok']:
        return dict(volts={}, gaps=[dict(reason=result['error'])], notes=plan.notes)
    found = {node: result['vectors'].get(plan.names.node(node).lower()) for node in nodes}
    return dict(volts={n: v[0] for n, v in found.items() if v}, gaps=[], notes=plan.notes)


class Analysis:
    """One analysis and its expectations, through the steps of STEPS."""

    def __init__(self, graph: Graph, items: Sequence[Report], layout: Any = None) -> None:
        self.graph, self.spec, self.layout = graph, items[0]['analysis'], layout
        nodes = [item['params']['node'] for item in items]
        if layout is None:
            self.items, self.plan = list(items), Plan(graph, self.spec, nodes)
        else:  # the same expectations on the saved board's copper, under their own row ids
            from pcbdc.sim.extract import LayoutPlan, layout_item

            self.items = [layout_item(item, layout) for item in items]
            self.plan = LayoutPlan(graph, self.spec, nodes, layout)

    def rows(self) -> list[Report]:
        solver = find()
        if solver is None:
            return [self._unverified(item, not_found()) for item in self.items]
        if self.plan.gaps:
            return [self._unverified(item, None, self.plan.gaps) for item in self.items]
        corners = self.plan.corners()
        results, reused = {}, 0
        for corner in corners:
            for refined in (False, True):
                text = self.plan.deck(corner, refined)
                result, hit = cached_run(solver, text, self.plan.saved())
                results[corner.name, refined] = result
                reused += hit
        failed = next((r for r in results.values() if not r['ok']), None)
        if failed is not None:
            reason = f'ngspice did not finish a deck of {self.spec["name"]}: {failed["error"]}'
            return [self._unverified(item, reason) for item in self.items]
        identity = solver.identity()
        extra = {} if self.layout is None else dict(layout=self.plan.evidence())
        return [
            judge(
                self.graph,
                item,
                self.plan,
                corners,
                results,
                solver=identity,
                reused=reused,
                runs=len(results),
                **extra,
            )  # fmt: skip
            for item in self.items
        ]

    def _unverified(self, item, reason, gaps=()):
        check = dict(what='simulated', status='unverified', reason=reason) if reason else dict(what='simulated')
        check = settle(check, (), gaps) if gaps else check
        return row(self.graph, item['id'], [check], **evidence(item), notes=self.plan.notes)


# ---- Part 2: the plan ----


class Corner(NamedTuple):
    name: str  # nominal, 'R1 ohms low', 'all high', ...
    ends: dict  # {quantity: 0 (low) | 2 (high)}; the rest nominal


class Plan:
    """The circuit of one analysis: SPICE names for nets and parts (names), the parts written as SPICE lines with
    the quantities they depend on, the sources of the rails and stimuli, the quantities with a spread (spreads),
    what is missing to write a deck (gaps: the rows are unverified), the claims the result rests on (claims) and
    what was approximated or left out (notes). Only what the expectation nets reach is written: a rail of the mode
    ends the search, so a deck holds the circuit between the nets asked about and the rails. An open rail (one with
    a source impedance; with a layout also one stated at a pin) is no ideal node: the passive parts on it are
    written too (on_rails), with its source behind them where the mode states it."""

    def __init__(self, graph: Graph, analysis: Report, nodes: Sequence[str]) -> None:
        self.graph, self.analysis, self.mode = graph, analysis, analysis['mode']
        self.conditions = {**NOMINAL, **self.mode.get('conditions', {})}
        self.names = Names()
        self.gaps, self.claims, self.notes = [], [], []
        self.ideal_capacitors: list[str] = []  # written without esr or esl: the impedance rows say so
        self.parallel: list[str] = []  # open rails whose capacitors sit at one node: the impedance rows say so
        self.spreads: dict[tuple, tuple[float, float, float]] = {}
        self.lines: list[tuple[str, Any]] = []  # (sort key, writer(corner, refined) -> lines)
        self.models: dict[str, str] = {}  # name -> text
        self.vectors = sorted(set(nodes))
        self.rail_names: dict[str, str] = {}  # node -> the name the mode states the rail by (a net or a pin)
        self.rails = self._rails()
        self.open_rails = {node for node in self.rails if self._is_open(node)}
        self.timeline = Timeline(self)
        self.owners = self._owners()
        self.reached = self._reach([*nodes, *self.timeline.nodes(), *self._source_nodes()])
        inner = self.reached - set(self.rails)
        written = {o for o, entry in self.owners.items() if entry['nodes'] & inner}
        self.on_rails = self._on_open_rails(written)
        self.reached |= {n for o in self.on_rails for n in self.owners[o]['nodes']}
        self._before_writing()
        for owner in sorted(written | self.on_rails):
            self._write_owner(owner)
        self._note_parallel()
        self._write_sources()
        self._after_writing()
        self.gaps += self.timeline.unused()
        if any(ref in self.owners and self.owners[ref]['device'].kind in _MODELLED for ref in self.mode['states']):
            self.notes.append('transistor states the mode gives are not imposed: the models decide them')

    # -- the steps of the plan --

    def _rails(self):
        """{node: [volts, tol]} of the rails the mode states, by net or by pin."""
        found = {}
        for name, (volts, tol) in self.mode['rails'].items():
            node = name
            if name not in self.graph.nodes and '.' in name:
                check = self.graph.pin(name)
                if 'node' not in check or check['status'] == 'fail':
                    self.gaps.append(dict(reason=check.get('reason', f'{name} is not a pin of a modelled part')))
                    continue
                node = check['node']
            found[node] = [volts, tol]
            self.rail_names[node] = name
            if tol:
                self.spreads['rail', node] = (1 - tol, 1.0, 1 + tol)
        return found

    def _source_nodes(self):
        a = self.analysis
        return [n for n in (a.get('drive'), a.get('inject')) if n]

    def _owners(self):
        """{owner: {part, device, elements, nodes}} of every fitted device and array member of the graph."""
        owners = {}
        for e in self.graph.elements:
            part, device = self.graph.device(e.ref)
            if part not in self.graph.parts or device is None:
                continue
            entry = owners.setdefault(e.ref, dict(part=part, device=device, elements=[], nodes=set()))
            entry['elements'].append(e)
            entry['nodes'].update(n for n in (e.a, e.b, *_poles(e)) if n is not None)
        for entry in owners.values():
            if entry['device'].kind in _MODELLED or (model_of(entry['device']) or {}).get('kind') == 'subckt':
                entry['nodes'].update(self._node(entry, role) for role in entry['device'].roles)
        return owners

    def _reach(self, start):
        """The nodes the start nodes reach through parts, without passing a rail of the mode."""
        joined = defaultdict(set)
        for entry in self.owners.values():
            for group in self._groups(entry):
                for node in group:
                    joined[node].update(group)
        reached, queue = set(), [n for n in start if n]
        while queue:
            node = queue.pop()
            if node in reached:
                continue
            reached.add(node)
            if node in self.rails:
                continue
            if node in self.graph.rails:
                self.gaps.append(
                    dict(
                        reason=f'rail {node} has no voltage in mode {self.mode["name"]}: state it with m.rail({node!r}, volts)'
                    )
                )
                continue
            queue.extend(joined[node] - reached)
        return reached

    def _is_open(self, node):
        """Whether a rail is no ideal node in this analysis: a source impedance lies behind it, so what hangs on the
        rail (its capacitors above all) shapes what is measured there. A layout adds rails stated at a pin."""
        impedances = self.analysis.get('impedances', {})
        return node in impedances or self.rail_names.get(node, node) in impedances

    def _on_open_rails(self, written):
        """The passive parts (capacitors, resistors, links) on the open rails, beyond what `written` holds: reached
        from an open rail through passive parts only, ending at the other rails; a branch that leads nowhere (a
        pull-up to a signal whose other parts are not simulated) is left out. A filtered branch behind a ferrite or a
        resistor is followed even where it is a board rail of its own: a passive network needs no level stated."""
        start = sorted(n for n in self.open_rails if n in self.reached)
        if not start:
            return set()
        by_node = defaultdict(set)
        for owner, entry in self.owners.items():
            if owner not in written and _passive(entry['device']):
                for node in entry['nodes']:
                    by_node[node].add(owner)
        settled = self.reached - self.open_rails  # nodes the walk reached: their parts are written as usual
        found, seen, queue = set(), set(start), list(start)
        while queue:
            for owner in sorted(by_node[queue.pop()] - found):
                found.add(owner)
                for node in self.owners[owner]['nodes'] - seen - settled:
                    if node in self.open_rails or node not in self.rails:
                        seen.add(node)
                        queue.append(node)
        loose = seen - self.open_rails
        while True:
            count = defaultdict(int)
            for owner in found:
                for node in self.owners[owner]['nodes']:
                    count[node] += 1
            ends = {o for o in found if any(count[n] == 1 for n in self.owners[o]['nodes'] & loose)}
            if not ends:
                return found
            found -= ends

    def _note_parallel(self):
        """On one node the copper between a rail's source, its capacitors and the pin asked about is absent: say so."""
        for node in sorted(self.open_rails):
            caps = sorted(
                o
                for o in self.on_rails
                if node in self.owners[o]['nodes'] and self.owners[o]['device'].kind == 'capacitor'
            )
            if caps and self.one_node(node):
                self.parallel.append(
                    f'{node}: on the netlist its {len(caps)} capacitor{"s" if len(caps) > 1 else ""} ({", ".join(caps)}) '
                    'and its source sit in parallel at one node, with no copper between them and the pin; '
                    '`pcbdc sim --layout` adds the copper'
                )
        self.notes += self.parallel

    def _groups(self, entry):
        """The sets of nodes a device joins: all of them for a modelled part, else per element (the ports of a part
        without a model are not joined to each other)."""
        device = entry['device']
        if device.kind in _MODELLED or (model_of(device) or {}).get('kind') == 'subckt':
            return [entry['nodes']]
        return [{n for n in (e.a, e.b, *_poles(e)) if n is not None} for e in entry['elements']]

    def _node(self, entry, role):
        pad = entry['device'].roles[role][0]
        return self.graph.parts[entry['part']]['pads'].get(pad, f'{entry["part"]}.{pad}')

    def _pin_node(self, entry, role):
        """The node a role's first pad is written at: its net, or with a layout the node of that pad."""
        return self.terminal(self._node(entry, role), entry['part'], entry['device'].roles[role][0])

    # -- where the circuit meets the copper: the netlist itself here; LayoutPlan (extract.py) puts pads on copper --

    def _before_writing(self):
        pass

    def _after_writing(self):
        pass

    def terminal(self, node: str, part: str, pad: str) -> str:
        """The node a pad of a part is written at: the node itself on the netlist."""
        return node

    def placed(self, entry: Report, e: Any) -> Any:
        """An element with its nodes at the terminals of its pads."""
        a = self.terminal(e.a, entry['part'], e.pads[0])
        b = None if e.b is None else self.terminal(e.b, entry['part'], e.pads[1])
        return e if (a, b) == (e.a, e.b) else e._replace(a=a, b=b)

    def source_node(self, node: str) -> str:
        """Where a rail's source, or the AC source, attaches on a node: the node itself on the netlist."""
        return node

    def rail_node(self, node: str) -> str:
        """Where a rail's own source attaches: where the AC source does, unless a layout puts it at its stated pin."""
        return self.source_node(node)

    def one_node(self, node: str) -> bool:
        """Whether every part on a net is written at one node: always on the netlist; with a layout, a net without
        its copper."""
        return True

    def probes(self, node: str) -> list[tuple[str, str]]:
        """(label, node) of the points an expectation on a node is measured at: the node itself, unlabelled."""
        return [('', node)]

    # -- parts --

    def _write_owner(self, owner):
        entry = self.owners[owner]
        device, model = entry['device'], model_of(entry['device'])
        for e in entry['elements']:
            if 'internal' in e.tags:  # pads of one role on two nodes: joined inside the part
                self._resistor(f'{owner}_{e.pads[0]}_{e.pads[1]}', self.placed(entry, e), R_MIN, None)
        if model and model.get('kind') == 'subckt':
            return self._subckt(owner, entry, model)
        if device.kind in _MODELLED:
            return self._modelled(owner, entry, model)
        for e in entry['elements']:
            if 'internal' not in e.tags:
                self._element(owner, entry, self.placed(entry, e))

    def _element(self, owner, entry, e):
        value, spreads, unknown = resolve(e.value, self.conditions)
        part = entry['part']
        if unknown:
            for name, reason in unknown.items():
                self.gaps.append(dict(ref=part, reason=f'{owner} {name}: {reason}'))
            return
        if e.kind == 'R':
            if 'pass' in e.tags and value.get('ohms') is None:
                return self._gap(part, f'{owner}: the internal path {e.pads[0]}-{e.pads[1]} has no ohms= in its model')
            return self._r(owner, entry, e, value, spreads)
        if e.kind == 'C':
            return self._c(owner, entry, e, value)
        if e.kind == 'SW':
            return self._sw(owner, entry, e)
        if e.kind == 'PORT':
            return self._port(owner, entry, e)
        if e.kind == 'D':
            return self._gap(
                part, f'{owner} ({entry["device"].kind}) has a junction: give it a SPICE model (with_model)'
            )
        self.notes.append(f'{owner}: {e.kind} element not simulated')

    def _r(self, owner, entry, e, value, spreads):
        ohms, henries = value.get('ohms'), entry['device'].props.get('henries')
        if ohms is None and henries is None:
            return self._gap(
                entry['part'],
                f'{owner}: resistance is not known: state ohms= (or henries= of an inductor) in its device model',
            )
        tol = value.get('tol') or 0.0
        if ohms is not None:
            low, nominal, high = spreads.get('ohms', (ohms, ohms, ohms))
            if tol or low != high:
                self.spreads['ohms', owner] = (low * (1 - tol), nominal, high * (1 + tol))
        if henries:
            middle = f'{owner}.L'
            self._inductor(owner, e.a, middle if ohms else e.b, henries)
            if ohms:
                self._resistor(owner, e._replace(a=middle), ohms, ('ohms', owner))
            return
        self._resistor(owner, e, ohms, ('ohms', owner))

    def _c(self, owner, entry, e, value):
        farads = value.get('farads')
        if farads is None:
            if entry['device'].kind == 'crystal':
                return self.notes.append(f'{owner}: crystal left open')
            return self._gap(entry['part'], f'{owner}: capacitance is not known: state farads= in its device model')
        props = entry['device'].props
        tol, derating = props.get('tol') or 0.0, props.get('derating') or 0.0
        if tol or derating:
            self.spreads['farads', owner] = (farads * (1 - tol) * (1 - derating), farads, farads * (1 + tol))
        if 'polarised' in e.tags:
            self.claims.append(self.graph.claim(entry['part'], 'pads', e.pads))
        esr, esl = props.get('esr_ohms'), props.get('esl_henries')
        if esl is None and props.get('srf_hz'):
            esl = 1 / ((2 * math.pi * props['srf_hz']) ** 2 * farads)
        if not esr and not esl:
            if not {'esr_ohms', 'esl_henries', 'srf_hz'} & set(props):
                self.ideal_capacitors.append(owner)
            return self._capacitor(owner, e.a, e.b, farads, ('farads', owner))
        used = [name for name in ('esr_ohms', 'esl_henries', 'srf_hz') if props.get(name) is not None]
        self.claims.append(self.graph.claim(entry['part'], 'electrical', used))
        self._capacitor(owner, e.a, f'{owner}.c', farads, ('farads', owner))
        if esl:
            self._inductor(f'{owner}.esl', f'{owner}.c', f'{owner}.esr' if esr else e.b, esl)
        if esr:
            self._resistor(f'{owner}.esr', e._replace(a=f'{owner}.esr' if esl else f'{owner}.c'), esr, None)

    def _sw(self, owner, entry, e):
        by, part = e.control['by'], entry['part']
        if by == 'manual':
            return self.timeline.switch(owner, part, e)
        if by == 'level':
            state = self.mode['states'].get(part)
            if state is None:
                return self._gap(
                    part,
                    f"{owner}: the state of its internal switch is not given: state it with m.state('{part}', ...)",
                )
            if state == 'on':
                self._resistor(owner, e, e.value.get('ohms') or R_MIN, None)
            return
        self._gap(part, f'{owner} ({entry["device"].kind}) switches by {by}: give it a SPICE model (with_model)')

    def _port(self, owner, entry, e):
        character = e.value['character']
        if character in _IGNORED:
            return
        self.timeline.port(owner, entry, e)

    def _modelled(self, owner, entry, model):
        device, part = entry['device'], entry['part']
        if model is None:
            return self._gap(
                part,
                f'{owner} ({device.kind}) has no SPICE model: give it one with with_model(device, spice_model(...)) '
                'or declare an approximation with with_model(device, ideal(reason))',
            )
        self.claims.append(self.graph.claim(part, 'pads', device.pads()))
        roles = {role: self._pin_node(entry, role) for role in device.roles}
        if model.get('ideal'):
            name, card, used = _ideal(owner, device)
            if card is None:
                return self._gap(
                    part, f'{owner}: an ideal approximation of a {device.kind} needs {used} in its device model'
                )
            self.claims.append(self.graph.claim(part, 'electrical', used))
            self.notes.append(
                f'{owner} is simulated as an ideal approximation ({_APPROXIMATION[device.kind]}): {model["reason"]}'
            )
            self.models[name] = card
            for capacitor in _ideal_capacitors(device):
                self._capacitor(f'{owner}_{capacitor[0]}', roles[capacitor[1]], roles[capacitor[2]], capacitor[3], None)
        else:
            if model.get('type') != _MODELLED[device.kind]:
                return self._gap(
                    part,
                    f'{owner}: its SPICE model {model["name"]} is of type {model.get("type")}, not {_MODELLED[device.kind]}',
                )
            name = self._model(part, model)
        letter = dict(diode='D', nmos='M', pmos='M', npn='Q', pnp='Q')[device.kind]
        nodes = dict(D=('a', 'k'), M=('d', 'g', 's', 's'), Q=('c', 'b', 'e'))[letter]
        self._line(letter, owner, [roles[r] for r in nodes], name)

    def _subckt(self, owner, entry, model):
        device = entry['device']
        missing = [p for p in model['pins'] if p not in device.roles]
        if missing:
            return self._gap(entry['part'], f'{owner}: its subcircuit pins name roles the device lacks: {missing}')
        self.claims.append(self.graph.claim(entry['part'], 'pads', device.pads()))
        name = self._model(entry['part'], model)
        self._line('X', owner, [self._pin_node(entry, role) for role in model['pins']], name)
        if any(pin.startswith(owner + '.') for pin in self.mode['ports']):
            self.notes.append(f'{owner}: drives the mode states for it are not applied: its model decides its pins')

    def _model(self, part, model):
        name = model['name']
        if name.lower() in {n.lower() for n in self.models} and self.models.get(name) != model['text']:
            self._gap(part, f'{part}: two different SPICE models are named {name}')
        self.models[name] = model['text']
        if not model.get('reviewed'):
            self.claims.append(
                dict(
                    ref=part,
                    claim='spice model',
                    status='unverified',
                    reason=f'{part}: SPICE model {name} ({model["source"]}) is not reviewed against the datasheet',
                )
            )
        valid = (model.get('valid') or {}).get('temperature_c')
        if valid and not valid[0] <= self.conditions['temperature_c'] <= valid[1]:
            self.claims.append(
                dict(
                    ref=part,
                    claim='spice model',
                    status='unverified',
                    reason=f'{part}: mode {self.mode["name"]} at {self.conditions["temperature_c"]} degC lies outside '
                    f'the range its SPICE model {name} is stated valid in ({valid[0]}..{valid[1]} degC)',
                )
            )
        return name

    def _gap(self, part, reason):
        self.gaps.append(dict(ref=part, reason=reason))

    # -- lines with quantities --

    def _resistor(self, owner, e, ohms, quantity):
        self._quantity_line('R', owner, e.a, e.b, ohms or R_MIN, quantity)

    def _capacitor(self, owner, a, b, farads, quantity):
        self._quantity_line('C', owner, a, b, farads, quantity)

    def _inductor(self, owner, a, b, henries):
        self._quantity_line('L', owner, a, b, henries, None)

    def _quantity_line(self, letter, owner, a, b, value, quantity):
        def write(corner, refined):
            return [
                f'{self.names.element(letter, owner)} {self.names.node(a)} {self.names.node(b)} {_num(self.at(quantity, value, corner))}'
            ]

        self.lines.append(((owner, letter, a), write))

    def _line(self, letter, owner, nodes, model):
        text = f'{self.names.element(letter, owner)} {" ".join(self.names.node(n) for n in nodes)} {model}'
        self.lines.append(((owner, letter), lambda corner, refined: [text]))

    def at(self, quantity, value, corner):
        """A value at a corner: the low or high end of its spread there, else nominal; a rail's spread scales it."""
        spread = self.spreads.get(quantity)
        if spread is None:
            return value
        end = corner.ends.get(quantity, 1)
        return value * spread[end] if quantity[0] == 'rail' else spread[end]

    def _write_sources(self):
        for node in sorted(n for n in self.rails if n in self.reached):
            self.lines.append(((' rail', node), self.timeline.rail(node)))
        a = self.analysis
        if a['kind'] == 'ac' and a.get('inject'):
            node = self.names.node(self.source_node(a['inject']))
            self.lines.append(((' source',), lambda corner, refined: [f'I_ac 0 {node} DC 0 AC 1']))
        elif a['kind'] == 'ac' and a['drive'] not in self.rails:
            node = self.names.node(self.source_node(a['drive']))
            self.notes.append(f'{a["drive"]}: driven by a 1 V AC source at 0 V DC')
            self.lines.append(((' source',), lambda corner, refined: [f'V_ac {node} 0 DC 0 AC 1']))
        for k, s in enumerate(x for x in a.get('stimuli', ()) if x['what'] == 'load'):
            self._write_load(k, s)

    def _write_load(self, k, s):
        """A current source from the load's node to its reference: DC, or PWL for a step or a pulse."""
        if 'pin' in s:
            check = self.graph.pin(s['pin'])
            if 'node' not in check or check['status'] == 'fail':
                return self.gaps.append(dict(reason=check.get('reason', f'load: {s["pin"]} is not a pin of the board')))
            ref = check['ref'].rpartition('.')[0] if check['ref'] not in self.graph.parts else check['ref']
            node = self.terminal(check['node'], self.graph.device(ref)[0], check['pads'][0])
        else:
            node = self.source_node(s['net'])
        reference = self.source_node(s['reference']) if s.get('reference') else '0'
        edge = self.timeline.edge
        if s.get('to_a') is None or self.analysis['kind'] != 'transient':
            wave = f'DC {_num(s["amps"])}'
        else:
            rise = s['rise_s'] or edge
            points = [(0.0, s['amps']), (s['at_s'], s['amps']), (s['at_s'] + rise, s['to_a'])]
            if s.get('for_s') is not None:
                points += [(s['at_s'] + s['for_s'], s['to_a']), (s['at_s'] + s['for_s'] + rise, s['amps'])]
            wave = _pwl_text(_increasing(points, edge))
        name = f'load{k + 1}.{s.get("pin") or s["net"]}'

        def write(corner, refined):
            n = self.names
            to = '0' if reference == '0' else n.node(reference)
            return [f'{n.element("I", name)} {n.node(node)} {to} {wave}']

        self.lines.append(((' source', 'load', k), write))

    # -- corners, vectors, the deck --

    def corners(self) -> list[Corner]:
        """Nominal; each quantity with a spread at its low and its high end alone; all low and all high. More than
        SETTINGS['corners'] decks: nominal, all low and all high only (said in the notes)."""
        names = sorted(self.spreads)
        found = [Corner('nominal', {})]
        if not names:
            return found
        single = [Corner(f'{_said(q)} {"low" if end == 0 else "high"}', {q: end}) for q in names for end in (0, 2)]
        if len(single) + 3 > SETTINGS['corners']:
            self.notes.append(f'{len(names)} quantities with a spread: only nominal, all low and all high are run')
            single = []
        both = [Corner('all low', dict.fromkeys(names, 0)), Corner('all high', dict.fromkeys(names, 2))]
        return found + single + (both if len(names) > 1 else [])

    def saved(self) -> list[str]:
        """The SPICE names of the vectors the expectations are measured on."""
        return [self.names.node(p) for n in self.vectors for _, p in self.probes(n)]

    def deck(self, corner: Corner, refined: bool = False) -> str:
        return write_deck(self, corner, refined)


def _poles(e):
    return [e.control[k] for k in ('plus', 'minus') if e.control and k in e.control]


def _passive(device):
    """A part that only conducts or stores, the kind an open rail's walk follows: a capacitor, resistor or link."""
    return device.kind in _PASSIVE and model_of(device) is None


def _said(quantity):
    kind, name = quantity
    return f'{name} {dict(rail="volts", ohms="ohms", farads="farads")[kind]}'


class Names:
    """SPICE-safe names: n_<net> for nodes, <letter>_<ref> for elements; unique without regard to case, since
    ngspice reads names in lower case. table() maps each back to the board's name."""

    def __init__(self) -> None:
        self.nodes: dict[str, str] = {}
        self.elements: dict[tuple[str, str], str] = {}
        self._taken: set[str] = {'0'}

    def node(self, name: str) -> str:
        if name not in self.nodes:
            self.nodes[name] = self._unique('n_' + _safe(name))
        return self.nodes[name]

    def element(self, letter: str, owner: str) -> str:
        if (letter, owner) not in self.elements:
            self.elements[letter, owner] = self._unique(f'{letter}_{_safe(owner)}')
        return self.elements[letter, owner]

    def _unique(self, base):
        name, i = base, 2
        while name.lower() in self._taken:
            name, i = f'{base}_{i}', i + 1
        self._taken.add(name.lower())
        return name

    def table(self) -> list[tuple[str, str]]:
        """(SPICE name, net) of every node, sorted."""
        return sorted([(alias, name) for name, alias in self.nodes.items()])

    def parts(self) -> list[tuple[str, str]]:
        """(SPICE name, part or source) of every element, sorted."""
        return sorted([(alias, owner) for (_, owner), alias in self.elements.items()])


def _safe(name):
    return re.sub(r'[^A-Za-z0-9_]', '_', str(name)) or '_'


class Timeline:
    """What changes over time: rails that move, switches, driven ports, each as levels at times; in an AC analysis
    only the levels at time 0 count."""

    def __init__(self, plan: Plan) -> None:
        self.plan, self.edge = plan, plan.analysis.get('stop_s', 1.0) * 1e-6
        self.stimuli, self.used = plan.analysis.get('stimuli', []), set()

    def nodes(self) -> list[str]:
        """Nodes the stimuli act on, so that the parts they act through are written."""
        graph, found = self.plan.graph, []
        for s in self.stimuli:
            if 'pin' in s:
                check = graph.pin(s['pin'])
                found += [check['node']] if 'node' in check else []
            elif 'ref' in s and s['ref'] in graph.parts:
                found += [n for n in graph.parts[s['ref']]['pads'].values()]
            elif 'net' in s:
                found.append(s['net'])
            if s.get('reference'):
                found.append(s['reference'])
        return found

    def _changes(self, match, start, value, toggle):
        """[(time, value)] of a quantity: its value at time 0, then each stimulus `match` accepts (value() reads the
        state or level it sets); a pulse toggles and comes back."""
        points = [(0.0, start)]
        for index, s in sorted(enumerate(self.stimuli), key=lambda pair: pair[1]['at_s']):
            if not match(s):
                continue
            self.used.add(index)
            if s['what'] == 'pulse':
                before = _value_at(points, s['at_s'])
                points += [(s['at_s'], toggle(before)), (s['at_s'] + s['for_s'], before)]
            else:
                points.append((s['at_s'], value(s)))
        return sorted(points, key=lambda p: p[0])

    def unused(self) -> list[Report]:
        """Gaps for stimuli that act on nothing written: a state of a part that is no switch, a port not simulated."""
        return [
            dict(
                reason=f'the stimulus {s["what"]} on {s.get("ref") or s.get("pin")} acts on no simulated switch or port'
            )
            for i, s in enumerate(self.stimuli)
            if s['what'] not in ('rail', 'load') and i not in self.used
        ]

    def switch(self, owner, part, e):
        states = self.plan.mode['states']
        stated = states.get(owner) or states.get(part)
        start = stated or ('on' if e.control.get('default') == 'closed' else 'off')
        points = self._changes(
            lambda s: s.get('ref') in (owner, part) and s['what'] in ('state', 'pulse'),
            start,
            lambda s: 'on' if s['state'] in ('on', 'closed') else 'off',
            lambda v: 'off' if v == 'on' else 'on',
        )
        plan = self.plan
        if self._kind() != 'transient' or len({v for _, v in points}) == 1:
            if points[0][1] == 'on':
                plan._resistor(owner, e, R_MIN, None)
            else:
                plan.notes.append(f'{owner}: open throughout')
            return
        plan.models['SW_CONTACT'] = CONTACT
        control = f'{owner}.control'

        def write(corner, refined):
            names = plan.names
            levels = [(t, 1.0 if v == 'on' else 0.0) for t, v in points]
            return [
                f'{names.element("S", owner)} {names.node(e.a)} {names.node(e.b)} {names.node(control)} 0 SW_CONTACT',
                f'{names.element("V", control)} {names.node(control)} 0 {self.pwl(levels)}',
            ]

        plan.lines.append(((owner, 'S'), write))

    def port(self, owner, entry, e):
        """A port of a part without a model: high impedance (with its internal pull), or driven through the
        resistance its voh or vol at a current gives, to the rail of its supply or ground port."""
        plan, graph, part = self.plan, self.plan.graph, entry['part']
        role = graph.role(e)
        names = {f'{part}.{role}', *(f'{part}.{pad}' for pad in entry['device'].roles[role])}
        character = e.value['character']
        stated = next((plan.mode['ports'][n] for n in sorted(names) if n in plan.mode['ports']), None)
        start = stated or ('released' if character in _INPUTS else None)
        if start is None:
            return plan._gap(
                part,
                f'{part}.{role}: a {character} port whose state mode {plan.mode["name"]} does not give: '
                f"state m.drive('{part}.{role}', 'high' or 'low') or m.release('{part}.{role}')",
            )
        points = self._changes(
            lambda s: s.get('pin') in names,
            start,
            lambda s: s['level'],
            lambda v: {'high': 'low', 'low': 'high'}.get(v, v),
        )
        if self._kind() != 'transient':
            points = points[:1]
        if character == 'open_drain':
            points = [(t, 'released' if v == 'high' else v) for t, v in points]
        if character in _INPUTS and any(v != 'released' for _, v in points):
            return plan._gap(part, f'{part}.{role} is an {character} port and cannot be driven')
        levels = {v for _, v in points}
        from pcbdc.circuit.solve import supplies

        supply, ground = supplies(graph, e)
        branches = {}
        for level in sorted(levels - {'released'}):
            limit = e.value.get('voh' if level == 'high' else 'vol')
            far = supply if level == 'high' else ground
            if limit is None:
                return plan._gap(
                    part, f'{part}.{role}: {"voh" if level == "high" else "vol"} is not stated in port(...)'
                )
            if far is not None and far not in plan.rails or (far is None and level == 'high'):
                return plan._gap(
                    part,
                    f'{part}.{role}: driving {level} needs its {"supply" if level == "high" else "ground"} as a rail of the mode',
                )
            rail = plan.rails[far][0] if far else 0.0
            ohms = (rail - limit[0] if level == 'high' else limit[0] - rail) / limit[1]
            if ohms <= 0:
                return plan._gap(part, f'{part}.{role}: its drive limit lies beyond its rail at {rail} V')
            branches[level] = (far, ohms)
        pull = e.value.get('pull')
        if pull and 'released' in levels:
            far = supply if pull[0] == 'up' else ground
            if far is not None and far not in plan.rails:
                return plan._gap(part, f'{part}.{role}: its internal pull needs its supply as a rail of the mode')
            branches['released'] = (far, pull[1])
        plan.claims.append(graph.claim(part, 'pads', entry['device'].roles[role]))
        plan.claims.append(graph.claim(part, 'electrical', [k for k in ('voh', 'vol', 'pull') if k in e.value]))
        plan.reached.update(far for far, _ in branches.values() if far)  # their rails are written as sources
        for level, (far, ohms) in sorted(branches.items()):
            far_at = far and plan.terminal(
                far, part, next((p for p, n in graph.parts[part]['pads'].items() if n == far), '')
            )
            self._branch(f'{owner}.{role}', level, e.a, far_at, ohms, points if len(levels) > 1 else None)

    def _branch(self, name, level, node, far, ohms, points):
        plan = self.plan
        far = far or '0'
        tag = f'{name}.{level}'

        def write(corner, refined):
            n = plan.names
            far_alias = '0' if far == '0' else n.node(far)
            if points is None:
                return [f'{n.element("R", tag)} {n.node(node)} {far_alias} {_num(ohms)}']
            levels = [(t, 1.0 if v == level else 0.0) for t, v in points]
            middle = n.node(tag)
            return [
                f'{n.element("R", tag)} {middle} {far_alias} {_num(ohms)}',
                f'{n.element("S", tag)} {n.node(node)} {middle} {n.node(tag + ".control")} 0 SW_CONTACT',
                f'{n.element("V", tag + ".control")} {n.node(tag + ".control")} 0 {self.pwl(levels)}',
            ]

        if points is not None:
            plan.models['SW_CONTACT'] = CONTACT
        plan.lines.append(((name, level), write))

    def rail(self, node):
        """The writer of a rail's source: DC, or PWL where stimuli move it; in series with its source impedance."""
        plan = self.plan
        volts = plan.rails[node][0]
        moves = [s for s in self.stimuli if s['what'] == 'rail' and s['net'] == node]
        impedances = plan.analysis.get('impedances', {})
        impedance = impedances.get(node) or impedances.get(plan.rail_names.get(node, node))
        ac = ' AC 1' if plan.analysis['kind'] == 'ac' and plan.analysis.get('drive') == node else ''
        target = plan.rail_node(node)

        def write(corner, refined):
            n = plan.names
            scale = plan.at(('rail', node), 1.0, corner)
            at = n.node(node + '.source') if impedance else n.node(target)
            if moves and plan.analysis['kind'] == 'transient':
                first = min(moves, key=lambda s: s['at_s'])
                level = first.get('from_v', volts)
                points = [(0.0, level)]
                for s in sorted(moves, key=lambda s: s['at_s']):
                    points += [(s['at_s'], level), (s['at_s'] + (s['rise_s'] or self.edge), s['volts'])]
                    level = s['volts']
                source = _pwl_text(_increasing([(t, v * scale) for t, v in points], self.edge))
            else:
                source = f'DC {_num(volts * scale)}{ac}'  # an AC or DC analysis: the level of the mode
            lines = [f'{n.element("V", node)} {at} 0 {source}']
            if impedance:
                ohms, henries = impedance
                inner = n.node(node + '.inner') if henries else n.node(target)
                lines.append(f'{n.element("R", node + ".source")} {at} {inner} {_num(max(ohms, R_MIN))}')
                if henries:
                    lines.append(f'{n.element("L", node + ".source")} {inner} {n.node(target)} {_num(henries)}')
            return lines

        return write

    def pwl(self, points):
        """PWL(t v ...) of levels that change at given times: each change takes `edge` seconds."""
        out, last = [], None
        for t, v in points:
            if last is None:
                out.append((0.0, v))
            elif v != last:
                out += [(max(t, out[-1][0]), last), (max(t, out[-1][0]) + self.edge, v)]
            last = v
        return _pwl_text(_increasing(out, self.edge))

    def _kind(self):
        return self.plan.analysis['kind']


def _increasing(points, edge):
    """PWL points with strictly increasing times: a repeated point is dropped, a jump takes `edge` seconds."""
    out = []
    for t, v in points:
        if out and t <= out[-1][0]:
            if v == out[-1][1]:
                continue
            t = out[-1][0] + edge
        out.append((t, v))
    return out


def _pwl_text(points):
    return 'PWL(' + ' '.join(f'{_num(t)} {_num(v)}' for t, v in points) + ')'


def _value_at(points, t):
    value = points[0][1]
    for at, v in points:
        if at <= t:
            value = v
    return value


_APPROXIMATION = dict(
    diode='a junction from vf',
    nmos='a level-1 MOSFET from vgs_th, vgs_on and rds_on',
    pmos='a level-1 MOSFET from vgs_th, vgs_on and rds_on',
    npn='a Gummel-Poon transistor from vbe and hfe_min',
    pnp='a Gummel-Poon transistor from vbe and hfe_min',
)


def _ideal(owner, device):
    """(model name, .model card, the properties used) of the approximation of a diode, MOSFET or BJT; card None
    when a property it needs is not stated (then `used` names it)."""
    p, name = device.props, f'IDEAL_{_safe(owner)}'
    if device.kind == 'diode':
        vf = p.get('vf')
        if vf is None:
            return name, None, 'vf'
        v, amps = _mid(vf), p.get('i_f') or 1e-3
        n = v / (0.025852 * math.log(amps / 1e-14))
        breakdown = f' BV={_num(p["vz"])} IBV=1m' if p.get('vz') else ''
        return name, f'.model {name} D(IS=1e-14 N={_num(n)}{breakdown})', ['vf', *(['i_f'] if 'i_f' in p else [])]
    if device.kind in ('nmos', 'pmos'):
        if any(p.get(k) is None for k in ('vgs_th', 'vgs_on', 'rds_on')):
            return name, None, 'vgs_th, vgs_on and rds_on'
        vto = _mid(p['vgs_th'])
        kp = 1 / (p['rds_on'] * (p['vgs_on'] - vto))
        sign = 1 if device.kind == 'nmos' else -1
        card = f'.model {name} {device.kind.upper()}(LEVEL=1 VTO={_num(sign * vto)} KP={_num(kp)})'
        return name, card, ['vgs_th', 'vgs_on', 'rds_on']
    if p.get('vbe') is None or p.get('hfe_min') is None:
        return name, None, 'vbe and hfe_min'
    n = _mid(p['vbe']) / (0.025852 * math.log(1e-3 / 1e-14))
    return (
        name,
        f'.model {name} {device.kind.upper()}(IS=1e-14 NF={_num(n)} BF={_num(p["hfe_min"])})',
        ['vbe', 'hfe_min'],
    )


def _ideal_capacitors(device):
    """(name, role a, role b, farads) of the capacitances an approximated MOSFET states (ciss, coss)."""
    p = device.props
    if device.kind not in ('nmos', 'pmos'):
        return []
    return [(n, a, b, p[n]) for n, a, b in (('ciss', 'g', 's'), ('coss', 'd', 's')) if p.get(n)]


def _mid(value):
    return (value[0] + value[-1]) / 2 if isinstance(value, (list, tuple)) else value


def _num(value):
    """A number as ngspice reads it, the same every time."""
    return f'{value:.9g}'


# ---- Part 3: writing a deck ----


def write_deck(plan: Plan, corner: Corner, refined: bool = False) -> str:
    """The deck of one corner: a title, a comment table of names, the sources, the parts in reference order, the
    models, the analysis and the vectors saved. refined: the numerics check's tighter step or tolerance."""
    a, mode = plan.analysis, plan.mode
    body = [line for _, write in sorted(plan.lines, key=lambda x: _key(x[0])) for line in write(corner, refined)]
    saved = plan.saved()
    lines = [
        f'pcbdc {plan.graph.netlist.board}: {a["kind"]} {a["name"]}, corner {corner.name}'
        + (', refined' if refined else ''),
        f'* mode {mode["name"]}' + (f': {mode["reason"]}' if mode.get('reason') else ''),
        *(f'* {note}' for note in plan.notes),
        '* nets',
        *(f'*   {alias:24} {name}' for alias, name in plan.names.table()),
        '* parts',
        *(f'*   {alias:24} {owner}' for alias, owner in plan.names.parts()),
        *body,
        *(text.rstrip('\n') for _, text in sorted(plan.models.items())),
        f'.options reltol={_num(SETTINGS["refine_reltol"] if refined and a["kind"] == "ac" else SETTINGS["reltol"])}',
        f'.temp {_num(plan.conditions["temperature_c"])}',
        _analysis_line(a, refined),
        '.save ' + ' '.join(f'v({name})' for name in saved),
        '.end',
    ]
    return '\n'.join(lines) + '\n'


def _key(key):
    return tuple(str(k) for k in key)


def _analysis_line(a, refined):
    if a['kind'] == 'op':
        return '.op'
    if a['kind'] == 'transient':
        step = (a.get('step_s') or a['stop_s'] / 1000) / (SETTINGS['refine_step'] if refined else 1)
        return f'.tran {_num(step)} {_num(a["stop_s"])} 0 {_num(step)}' + (' uic' if a['start'] == 'zero' else '')
    points = a['points'] * (SETTINGS['refine_points'] if refined else 1)
    return f'.ac dec {points} {_num(a["start_hz"])} {_num(a["stop_hz"])}'


# ---- Part 4: finding ngspice ----
# In this order: the environment variable, the ngspice program on the path, the shared library KiCad ships (and on
# Linux the system's libngspice, which KiCad packages depend on). KiCad is required by pcbdc anyway, so the library
# gives every user SPICE without a second install.

KICAD_LIBRARIES = (
    '/Applications/KiCad/KiCad.app/Contents/Frameworks/libngspice.0.dylib',
    '/Applications/KiCad/KiCad.app/Contents/PlugIns/sim/libngspice.dylib',
    '/usr/lib/x86_64-linux-gnu/libngspice.so.0',
    '/usr/lib/aarch64-linux-gnu/libngspice.so.0',
    '/usr/lib64/libngspice.so.0',
    '/usr/lib/libngspice.so.0',
    '/usr/local/lib/libngspice.so.0',
    'C:/Program Files/KiCad/10.0/bin/ngspice.dll',
    'C:/Program Files/KiCad/9.0/bin/ngspice.dll',
)
_IDENTITY: dict[tuple, Report] = {}


class Solver(NamedTuple):
    way: str  # 'program' (ngspice -b) or 'library' (libngspice through ctypes)
    path: str

    def identity(self) -> Report:
        """{way, path, version, size}: what produced a result. Asking the version runs the solver once per process."""
        size = os.path.getsize(self.path)
        key = (self.way, self.path, size)
        if key not in _IDENTITY:
            _IDENTITY[key] = dict(way=self.way, path=self.path, version=version(self), size=size)
        return _IDENTITY[key]


def find() -> Solver | None:
    """The ngspice to use: $PCBDC_NGSPICE (the program or the library), `ngspice` on the path, then libngspice."""
    stated = os.environ.get(ENVIRONMENT)
    if stated:
        path = Path(stated).expanduser()
        return Solver(_way(path), str(path)) if path.is_file() else None
    program = shutil.which('ngspice')
    if program:
        return Solver('program', program)
    found = ctypes.util.find_library('ngspice')
    for path in (*KICAD_LIBRARIES, *([found] if found and os.path.isabs(found) else [])):
        if os.path.isfile(path):
            return Solver('library', path)
    return None


def not_found() -> str:
    """The reason of a row when no ngspice is found."""
    stated = os.environ.get(ENVIRONMENT)
    if stated:
        return f'ngspice not found: {ENVIRONMENT}={stated} is not a file'
    return (
        f"ngspice not found: neither the ngspice program on the path nor KiCad's libngspice; install KiCad or ngspice, "
        f'or set {ENVIRONMENT} to the ngspice program or libngspice'
    )


def _way(path):
    name = path.name.lower()
    return 'library' if name.endswith(('.dylib', '.dll')) or '.so' in name else 'program'


def version(solver: Solver) -> str:
    """ngspice's version ('45.2'), from the program's -v or from what the library says when it starts."""
    if solver.way == 'program':
        out = subprocess.run([solver.path, '-v'], capture_output=True, text=True, timeout=60).stdout
    else:
        out = _child(solver, [], 60).get('banner', '')
    found = re.search(r'ngspice-(\S+)', out)
    return found.group(1) if found else 'unknown'


# ---- Part 5: running a deck in a child process ----
# Always a separate process with a time limit: a crash or a hang of the simulator cannot take pcbdc down, and its
# licence stays its own. The program writes an ASCII raw file; the library child (a Python process that runs
# child()) loads libngspice with ctypes, sends the deck with ngSpice_Circ, runs it with ngSpice_Command and reads
# the vectors with ngGet_Vec_Info.


def simulate(solver: Solver, text: str, vectors: Sequence[str]) -> Report:
    """{ok, error, scale [..], vectors {name: [..] or [[re, im], ..]}} of one deck."""
    if solver.way == 'program':
        return _program(solver, text, vectors)
    found = _child(solver, [text], SETTINGS['limit_s'])
    return found['results'][0] if found.get('results') else dict(ok=False, error=found.get('error', 'no result'))


def _program(solver, text, vectors):
    with tempfile.TemporaryDirectory(prefix='pcbdc-spice-') as folder:
        deck, raw = Path(folder) / 'deck.cir', Path(folder) / 'out.raw'
        deck.write_text(text)
        env = dict(os.environ, SPICE_ASCIIRAWFILE='1')
        try:
            done = subprocess.run(
                [solver.path, '-b', '-r', str(raw), str(deck)],
                capture_output=True,
                text=True,
                timeout=SETTINGS['limit_s'],
                env=env,
                cwd=folder,
            )
        except subprocess.TimeoutExpired:
            return dict(ok=False, error=f'no result within {SETTINGS["limit_s"]} s')
        if done.returncode != 0 or not raw.is_file():
            return dict(ok=False, error=_first_error(done.stdout + done.stderr) or f'exit status {done.returncode}')
        return pick(parse_raw(raw.read_text()), vectors)


def _child(solver, decks, limit):
    """Run decks through the library in a child Python: {banner, results} or {error}."""
    request = json.dumps(dict(library=solver.path, decks=decks, vectors=None))
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(Path(__file__).resolve().parents[2]), os.environ.get('PYTHONPATH', '')]),
    )
    try:
        done = subprocess.run(
            [sys.executable, '-c', 'from pcbdc.sim.spice import child; child()'],
            input=request,
            capture_output=True,
            text=True,
            timeout=limit * max(1, len(decks)),
            env=env,
            cwd=str(Path(solver.path).parent),
        )
    except subprocess.TimeoutExpired:
        return dict(error=f'no result within {limit} s')
    last = done.stdout.strip().splitlines()[-1:] or ['']
    try:
        return json.loads(last[0])
    except ValueError:
        return dict(
            error=f'the simulator process ended with status {done.returncode}: {(done.stderr or "").strip()[-300:]}'
        )


def child() -> None:
    """The library child: read {library, decks} from stdin, print {banner, results} as one JSON line."""
    request = json.loads(sys.stdin.read())
    out = []
    send_char = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
    send_stat = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
    on_exit = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_int, ctypes.c_void_p)
    running = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_bool, ctypes.c_int, ctypes.c_void_p)
    callbacks = [
        send_char(lambda text, ident, user: out.append(text.decode(errors='replace')) or 0),
        send_stat(lambda text, ident, user: 0),
        on_exit(lambda status, unload, quit, ident, user: out.append(f'stderr exit {status}') or 0),
        running(lambda busy, ident, user: 0),
    ]
    lib = ctypes.CDLL(request['library'])
    lib.ngSpice_Init.argtypes = [
        send_char,
        send_stat,
        on_exit,
        ctypes.c_void_p,
        ctypes.c_void_p,
        running,
        ctypes.c_void_p,
    ]
    lib.ngSpice_Command.argtypes = [ctypes.c_char_p]
    lib.ngSpice_Circ.argtypes = [ctypes.POINTER(ctypes.c_char_p)]
    lib.ngSpice_CurPlot.restype = ctypes.c_char_p
    lib.ngSpice_AllVecs.restype = ctypes.POINTER(ctypes.c_char_p)
    lib.ngSpice_AllVecs.argtypes = [ctypes.c_char_p]
    lib.ngGet_Vec_Info.restype = ctypes.POINTER(_VectorInfo)
    lib.ngGet_Vec_Info.argtypes = [ctypes.c_char_p]
    lib.ngSpice_Init(*callbacks[:3], None, None, callbacks[3], None)
    banner = ' '.join(out)
    results = []
    for text in request['decks']:
        del out[:]
        lines = [line.encode() for line in text.splitlines()]
        array = (ctypes.c_char_p * (len(lines) + 1))(*lines, None)
        failed = lib.ngSpice_Circ(array) != 0 or lib.ngSpice_Command(b'run') != 0
        error = _first_error('\n'.join(out))
        results.append(dict(ok=False, error=error or 'ngspice reported a failure') if failed or error else _read(lib))
        lib.ngSpice_Command(b'remcirc')
        lib.ngSpice_Command(b'destroy all')
    print(json.dumps(dict(banner=banner, results=results)))


class _VectorInfo(ctypes.Structure):
    _fields_ = [
        ('name', ctypes.c_char_p),
        ('type', ctypes.c_int),
        ('flags', ctypes.c_short),
        ('realdata', ctypes.POINTER(ctypes.c_double)),
        ('compdata', ctypes.POINTER(ctypes.c_double)),
        ('length', ctypes.c_int),
    ]


def _read(lib):
    """Every vector of the current plot: the scale (time or frequency) and the node voltages."""
    plot = lib.ngSpice_CurPlot()
    names, vectors, i = lib.ngSpice_AllVecs(plot), {}, 0
    while names[i]:
        name = names[i].decode()
        info = lib.ngGet_Vec_Info(f'{plot.decode()}.{name}'.encode()).contents
        if info.flags & 2:  # complex
            vectors[name] = [[info.compdata[2 * k], info.compdata[2 * k + 1]] for k in range(info.length)]
        else:
            vectors[name] = [info.realdata[k] for k in range(info.length)]
        i += 1
    return _arrange(plot.decode(), vectors)


def _first_error(text):
    """The first line of ngspice's output that reports an error (its harmless warnings left out)."""
    for line in text.splitlines():
        line = line.removeprefix('stderr ').strip()
        if re.search(r'error|too small|singular|fatal|exit \d', line, re.IGNORECASE) and 'spinit' not in line:
            return line[:300]
    return ''


def parse_raw(text: str) -> list[Report]:
    """The plots of an ASCII raw file: [{name, vectors {name: [..]}}], complex values as [re, im]."""
    plots, lines, i = [], text.splitlines(), 0
    while i < len(lines):
        if not lines[i].startswith('Plotname:'):
            i += 1
            continue
        plot, header = dict(name=lines[i].split(':', 1)[1].strip()), {}
        i += 1
        while not lines[i].startswith('Variables:'):
            key, _, value = lines[i].partition(':')
            header[key.strip()] = value.strip()
            i += 1
        count, points = int(header['No. Variables']), int(header['No. Points'])
        names = [lines[i + 1 + k].split()[1] for k in range(count)]
        i += 1 + count + 1  # the variables, then 'Values:'
        values = [[] for _ in names]
        tokens = []
        while len(tokens) < points * (count + 1) and i < len(lines):
            tokens += lines[i].split()
            i += 1
        for p in range(points):
            row_ = tokens[p * (count + 1) + 1 : (p + 1) * (count + 1)]
            for k, token in enumerate(row_):
                values[k].append([float(x) for x in token.split(',')] if ',' in token else float(token))
        plot['vectors'] = dict(zip(names, values))
        plots.append(plot)
    return plots


def pick(plots: Sequence[Report], vectors: Sequence[str]) -> Report:
    """The result of the analysis plot of a raw file: the last one, unless that is an operating point beside
    another analysis."""
    chosen = [p for p in plots if 'operating' not in p['name'].lower()] or plots
    if not chosen:
        return dict(ok=False, error='no analysis in the raw file')
    return _arrange(chosen[-1]['name'], chosen[-1]['vectors'])


def _arrange(plot, vectors):
    """{ok, scale, vectors {node: values}, complex} with names as the deck wrote them (lower case, v(...) off)."""
    found = {re.sub(r'^v\((.*)\)$', r'\1', name.lower().split('.')[-1]): values for name, values in vectors.items()}
    scale = found.pop('time', None) or found.pop('frequency', None)
    if scale is None:  # an operating point: one value per vector
        if not found or not re.match(r'op|operating', plot.lower()):
            return dict(ok=False, error=f'no time or frequency in plot {plot}')
        scale = []
    complex_ = bool(scale) and isinstance(scale[0], list)
    return dict(ok=True, plot=plot, scale=[s[0] if complex_ else s for s in scale], vectors=found, complex=complex_)


# ---- Part 6: judging ----


def judge(
    graph: Graph,
    item: Report,
    plan: Plan,
    corners: Sequence[Corner],
    results: Mapping[tuple[str, bool], Report],
    **evidence_: Any,
) -> Report:
    """The row of one expectation: measured at every corner, as declared and refined. A corner fails outside the
    limit; it is unverified where the refined run moves the measurement by more than SETTINGS['share'] of its
    slack (or changes the verdict). Then the claims the plan rests on: an unreviewed model leaves a passing row
    unverified, a failing one stays failing."""
    probes = plan.probes(item['params']['node'])
    table, statuses = [], []
    for corner in corners:
        for label, node in probes:
            alias = plan.names.node(node)
            base, fine = (_measured(item, results[corner.name, refined], alias) for refined in (False, True))
            status = 'pass' if base.ok else 'fail'
            if not settled(base, fine):
                status = 'unverified'
            statuses.append(status)
            table.append(
                dict(
                    corner=corner.name + (f' at {label}' if label else ''),
                    measured=base.said,
                    refined=fine.said,
                    status=status,
                    value=base.value,
                    slack=_finite(base.slack),
                )
            )
    check = _check(item, table, statuses, plan)
    ideal = ideal_note(item, plan)
    if ideal and check['status'] == 'pass':
        check = dict(check, note=f'{check["note"]}; {ideal}')
    if item['expect'] == 'impedance' and plan.parallel:  # pass or fail: the row holds no copper between them
        field = 'note' if check['status'] == 'pass' else 'reason'
        check = dict(check, **{field: '; '.join([check[field], *plan.parallel])})
    check = settle(check, plan.claims)
    slack = slack_record(item['expect'], item['params'], table)
    notes = [*plan.notes, *([ideal] if ideal else [])]
    return row(graph, item['id'], [check], **evidence(item), corners=table, slack=slack, notes=notes, **evidence_)


def ideal_note(item: Report, plan: Plan) -> str:
    """For an impedance expectation: which capacitors were written ideal (no esr_ohms, esl_henries or srf_hz), the
    reason the measured impedance can be lower than the real parts give above their resonance. '' otherwise."""
    if item['expect'] != 'impedance' or not plan.ideal_capacitors:
        return ''
    names = sorted(plan.ideal_capacitors)
    return (
        f'ideal capacitors {", ".join(names)}: no esr_ohms, esl_henries or srf_hz stated, so the impedance can look '
        'lower than the real parts give above their resonance'
    )


def _measured(item, result, alias):
    values = result['vectors'].get(alias.lower())
    if values is None:
        return Measure(None, False, -math.inf, f'{alias} not in the result')
    return measure(item['expect'], item['params'], result['scale'], values)


def settled(base: Measure, fine: Measure) -> bool:
    """Whether the refined run confirms the measurement: same verdict, and a move within the share of the slack."""
    if base.ok != fine.ok or (base.value is None) != (fine.value is None):
        return False
    if base.value is None:
        return True
    return abs(base.value - fine.value) <= SETTINGS['share'] * abs(base.slack) or base.value == fine.value


def _check(item, table, statuses, plan):
    p, expect, node = item['params'], item['expect'], item['params']['node']
    limit = _limit_words(expect, p)
    check = dict(
        what='simulated',
        expect=expect,
        node=node,
        limit=limit,
        value=_span(expect, [r['value'] for r in table]) or ', '.join(dict.fromkeys(r['measured'] for r in table)),
    )
    failing = [r for r, s in zip(table, statuses) if s == 'fail']
    moved = [r for r, s in zip(table, statuses) if s == 'unverified']
    if failing:
        worst = min(failing, key=lambda r: -math.inf if r['slack'] is None else r['slack'])
        return dict(check, status='fail', reason=f'{node} {limit}: {worst["measured"]} at corner {worst["corner"]}')
    if moved:
        r = moved[0]
        return dict(
            check,
            status='unverified',
            reason=f'numerics: at corner {r["corner"]} {node} measures {r["measured"]}, with a '
            f'{"tighter tolerance" if plan.analysis["kind"] == "ac" else "ten times finer time step"} {r["refined"]}: '
            f'more than {SETTINGS["share"]:.0%} of its slack; '
            + ('declare a smaller step_s' if plan.analysis['kind'] == 'transient' else 'declare more points'),
        )
    approximations = [n for n in plan.notes if 'ideal approximation' in n]
    note = f'{node} {limit} at {len(table)} corner{"s" if len(table) > 1 else ""}: measured {check["value"]}'
    return dict(check, status='pass', note='; '.join([note, *approximations]))


_UNITS = dict(below='V', above='V', value='V', reaches='s', settles='s', corner='Hz', impedance='ohm')


def _span(expect, values):
    """The measured values of the corners as one range in words ('3.33..4.07 V'); '' when one has no value."""
    if not values or any(v is None for v in values):
        return ''
    low, high = min(values), max(values)
    if expect in _UNITS:
        unit = _UNITS[expect]
        return si(low, unit) if low == high else f'{si(low, unit)}..{si(high, unit)}'
    unit = dict(gain='dB', phase='deg')[expect]
    return f'{low:.4g} {unit}' if low == high else f'{low:.4g}..{high:.4g} {unit}'


def _limit_words(expect, p):
    if expect in ('below', 'above'):
        return f'stays {expect} {si(p["volts"], "V")}' + (f' after {si(p["after_s"], "s")}' if p['after_s'] else '')
    if expect == 'reaches':
        return f'reaches {si(p["volts"], "V")} within {si(p["within_s"], "s")}'
    if expect == 'settles':
        return f'settles within {p["band"][0]}..{p["band"][1]} V by {si(p["by_s"], "s")}'
    if expect == 'value':
        return f'lies within {p["between"][0]}..{p["between"][1]} V at {si(p["at_s"], "s")}'
    if expect == 'corner':
        return f'has its -{p["drop_db"]} dB corner within {si(p["within_hz"][0], "Hz")}..{si(p["within_hz"][1], "Hz")}'
    where = f'at {si(p["at_hz"], "Hz")}' if 'at_hz' in p else f'over {si(p["band"][0], "Hz")}..{si(p["band"][1], "Hz")}'
    low, high = dict(gain=('min_db', 'max_db'), phase=('min_deg', 'max_deg'), impedance=(None, 'max_ohm'))[expect]
    bounds = [
        f'>= {p[low]}' if low and p.get(low) is not None else '',
        f'<= {p[high]}' if p.get(high) is not None else '',
    ]
    unit = dict(gain='dB', phase='deg', impedance='ohm')[expect]
    return f'{expect} {where} {" and ".join(b for b in bounds if b)} {unit}'


def _finite(x):
    return x if x is None or math.isfinite(x) else None


# ---- Part 7: the result cache ----


def cache_key(solver: Report, text: str) -> str:
    """The key of one deck's result: its text (which holds every model's text), the solver and SETTINGS."""
    return hashlib.sha256(
        json.dumps(dict(deck=text, solver=solver, settings=SETTINGS), sort_keys=True).encode()
    ).hexdigest()


def results() -> Path:
    """Where results are cached: <cache>/sim/results ($PCBDC_CACHE_DIR, else .cache/ in the pcbdc checkout)."""
    return cache_root() / 'sim' / 'results'


def cached_run(solver: Solver, text: str, vectors: Sequence[str]) -> tuple[Report, bool]:
    """(result, True when it came from the cache) of one deck. Failed runs are not cached."""
    found = cached(solver, text)
    if found is not None:
        return found, True
    return keep(solver, text, simulate(solver, text, vectors), vectors), False


def cached(solver: Solver, text: str) -> Report | None:
    """The cached result of a deck, or None."""
    try:
        return json.loads((results() / f'{cache_key(solver.identity(), text)}.json').read_text())
    except (OSError, ValueError):
        return None


def keep(solver: Solver, text: str, result: Report, vectors: Sequence[str]) -> Report:
    """Cache a successful result with the solver's identity and only the vectors asked for; returns it as kept."""
    if not result.get('ok'):
        return result
    identity = solver.identity()
    wanted = {x.lower() for x in vectors}
    result = dict(result, solver=identity, vectors={k: v for k, v in result['vectors'].items() if k in wanted})
    path = results() / f'{cache_key(identity, text)}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_suffix('.tmp').write_text(json.dumps(result))
    path.with_suffix('.tmp').replace(path)
    return result
