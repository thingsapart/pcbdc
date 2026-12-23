# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The DC operating point of the part of a conduction graph that reaches given nodes, in one operating mode. Pure
Python, without a dependency. modes.py states its expectations on this solution.

    mode = dict(name='run', rails={'3V3': [3.3, 0.05], 'GND': [0, 0]}, ports={'U1.tx': 'high'}, states={})
    found = solve(graph, mode, nodes=['RX'])
    found['nodes']['RX']         # [min, max] volts over the solved corners
    found['gaps']                # why a value does not exist, each with its remedy; empty when all was computed

The cut is what the queried nodes reach without passing a rail of the mode. Every branch is a resistance, with a
source in series where it has one, so plain nodal analysis by elimination suffices: a 0 ohm part, a closed
contact, a mate and a conducting junction get R_MIN. Junction and channel states are assumed, the linear circuit
is solved and the states are corrected until they agree with the voltages. That is repeated at the nominal corner
and at every combination of the ends of each quantity that has a spread (rail tolerance, resistor tolerance,
forward-voltage range, leakage of both signs per node): for fixed states a node voltage is monotonic in each of
them, so its extremes lie at such corners. Nothing is estimated: what cannot be computed is a gap with a remedy.

Parts
  1. solve: the solution as intervals over the corners
  2. What ports and elements are called: port, supplies, label
  3. The cut: the sub-circuit of one query, each quantity as (low, nominal, high)
  4. One corner: states assumed, the linear circuit solved, states corrected until they agree
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from itertools import product
import re
from typing import TYPE_CHECKING, Any

from pcbdc.circuit.devices import NOMINAL, described, resolve
from pcbdc.circuit.graph import solve_linear

if TYPE_CHECKING:
    from pcbdc.board import PinRef, Report
    from pcbdc.circuit.graph import Check, Element, Graph

R_MIN = 1e-3  # ohms of a 0 ohm part, a closed contact, a mate and a conducting junction
G_OFF = 1e-9  # siemens across blocking junctions and channels, only around nodes nothing else holds
PARAMETERS = 12  # quantities with a spread: 2 ** n corners besides the nominal one, else unverified
ROUNDS = 30  # state iterations per corner
_EPS = 1e-12
_STATES = dict(on='on', closed='on', off='off', open='off')
_INPUTS, _IGNORED = ('input', 'analog'), ('supply', 'ground', 'nc', 'contact')
_SUPPLIES = ('switching_supply', 'linear_supply')  # kinds whose EN input current is a constructor argument


# ---- Part 1: solve ----


def solve(
    graph: Graph,
    mode: Mapping[str, Any],
    nodes: Iterable[str] = (),
    refs: Iterable[str] = (),
    strong: bool = False,
    thevenin: bool = False,
    corners: list[dict[str, int]] | None = None,
) -> Report:
    """The DC solution of what `nodes` and the elements of the parts `refs` reach without passing a rail.
    A driving port is the weakest driver its voh or vol allows; strong=True: the strongest, where it states its
    short-circuit current i_short (ports[label]['bound'] says which was used).
    mode: {name, rails {net: [volts, tol]}, ports {pin: high | low | released}, states {ref: on | off}, conditions
    {name: value} (for part behaviours; optional)}.
    Returns {nodes {node: [min, max] V}, currents {label: [min, max] A}, states {label: [states]}, floating
    {node: ' (it controls Q1)' or ''}, corners (solved), samples (one per solved corner: volts, currents by
    label, states by label), ports {label: {node, state, character, ohms, i_max}}, limits [{ref, property, of,
    value}], gaps [{reason, parts; ref where a property is missing}] (why no value exists, with the remedy), claims (the pads and
    electrical claims it rests on), problems (failing terminal checks of the mode's pins)}. A port current is
    what the port sources into its net. Corners with a gap are not part of the intervals. thevenin=True: each sample
    also holds ohms {node: the resistance each queried node sees in that corner's settled state} (edge times). Each
    sample holds its corner ({quantity: 0 low or 2 high}); corners: those to solve besides the nominal one, as samples
    of a solve of the same graph and mode give them (default: every combination)."""
    cut = _Cut(graph, mode, list(nodes), set(refs), strong)
    names = {i: label(graph, graph.elements[i]) for i in cut.used}
    found = dict(
        nodes={},
        currents={},
        states={},
        floating={},
        corners=0,
        samples=[],
        ports=cut.ports,
        limits=[],
        gaps=cut.gaps,
        claims=[],
        problems=cut.problems,
    )
    spread = [key for key, (low, _, high) in cut.values.items() if low != high]
    if len(spread) > PARAMETERS:
        cut._gap(
            [],
            f'{len(spread)} quantities with a spread reach {", ".join(nodes) or ", ".join(refs)}: more than '
            f'{PARAMETERS} (2**{PARAMETERS} corners) are not solved: state a node between as a rail of the mode',
        )
    seen, ported = set(), {p['index'] for p in cut.ports.values()}
    every = (
        [dict(zip(spread, ends)) for ends in product((0, 2), repeat=len(spread)) if spread]
        if corners is None
        else corners
    )
    for chosen in [] if cut.gaps else [{}] + every:
        sample = cut.corner(chosen)
        states = {names[i]: state for i, state in sample['states'].items()}
        for name, state in states.items():
            found['states'].setdefault(name, set()).add(state)
        if sample['gaps']:
            for gap in sample['gaps']:  # once per kind of gap, with the numbers of the first corner that shows it
                kind = re.sub(r'-?\d[\d.e-]*', '', gap['reason'])
                if kind not in seen:
                    seen.add(kind)
                    found['gaps'].append(gap)
            continue
        currents = {names[i]: -amps if i in ported else amps for i, amps in sample['currents'].items()}
        found['corners'] += 1
        found['samples'].append(
            dict(
                volts=sample['volts'],
                currents=currents,
                states=states,
                corner=chosen,
                **({'ohms': {node: cut.thevenin(sample['network'], node) for node in nodes}} if thevenin else {}),
            )
        )
        found['floating'].update({node: cut.watch[node] for node in sample['floating'] if node in cut.watch})
        for key, values in (('nodes', sample['volts']), ('currents', currents)):
            for name, value in values.items():
                low, high = found[key].get(name, (value, value))
                found[key][name] = [min(low, value), max(high, value)]
    found.update(
        limits=list(cut.limits.values()),
        claims=cut.claims(),
        states={name: sorted(states) for name, states in found['states'].items()},
    )
    return found


# ---- Part 2: what ports and elements are called ----


def port(graph: Graph, pin: PinRef) -> tuple[Check, int | None]:
    """(terminal check, index of its PORT element or None) of 'REF.ROLE' or 'REF.PAD'."""
    check = graph.pin(pin)
    return check, next(
        (
            i
            for i, e in enumerate(graph.elements)
            if e.kind == 'PORT' and e.ref == check['ref'] and e.pads[0] in check.get('pads', ())
        ),
        None,
    )


def supplies(graph: Graph, element: Element) -> tuple[str | None, str | None]:
    """(supply node, ground node) the levels of an ic port refer to: the port its `supply` names, else the only
    supply port of the model; its only ground port. None where the model has none, or several."""
    part, device = graph.device(element.ref)
    ports = device.props.get('ports', {})

    def node(names):
        return graph.parts[part]['pads'].get(device.roles[names[0]][0]) if len(names) == 1 else None

    named = element.value.get('supply')
    return (
        node([named] if named in ports else [n for n, p in ports.items() if p['character'] == 'supply']),
        node([n for n, p in ports.items() if p['character'] == 'ground']),
    )


def label(graph: Graph, element: Element) -> str:
    """What an element is called in results: 'U1.TX' (a port), 'Q1' (channel), 'Q1 body', 'U2 pass 3-4'."""
    if element.kind == 'PORT':
        return f'{element.ref}.{graph.role(element)}'
    tag = next((t for t in ('body', 'junction', 'internal', 'pass') if t in element.tags), None)
    return (
        element.ref
        if tag is None
        else f'{element.ref} {tag}' + (f' {element.pads[0]}-{element.pads[1]}' if tag in ('internal', 'pass') else '')
    )


def _low(value):
    return value[0] if isinstance(value, (list, tuple)) else value


# ---- Part 3: the cut: the sub-circuit of one query ----


class _Cut:
    """The sub-circuit of one query: free nodes, the elements between them and the rails, each quantity as
    (low, nominal, high) under `values`, what the model could not be built from (gaps), the limits read
    (limits) and the pads and properties of each part it rests on."""

    def __init__(self, graph, mode, nodes, refs, strong=False):
        self.graph, self.mode, self.strong, self.elements, self.spreads, self.unknown = (
            graph,
            mode['name'],
            strong,
            [],
            {},
            {},
        )
        for i, e in enumerate(graph.elements):  # behaviours at the conditions of the mode
            if e.value.get('behaviours'):
                value, self.spreads[i], self.unknown[i] = resolve(e.value, mode.get('conditions', {}))
                e = e._replace(value=value)
            self.elements.append(e)
        self.values, self.gaps, self.limits, self.problems = {}, [], {}, []
        self.pads, self.props = defaultdict(set), defaultdict(set)
        self.rails = set()
        for net, (volts, tol) in mode['rails'].items():
            net = self._node(net)
            for node in graph.group(net) if net else ():  # rails that mates join are one
                self.rails.add(node)
                self.values['rail', node] = (volts - abs(volts) * tol, volts, volts + abs(volts) * tol)
        self.fixed = {i: self._stated(e, mode['states']) for i, e in enumerate(self.elements) if e.kind == 'SW'}
        self.driven = {}
        for pin, state in mode['ports'].items():
            check, index = port(graph, pin)
            if index is None:
                self.problems.append(
                    check
                    if check['status'] != 'pass'
                    else dict(check, status='fail', reason=f'{pin} is not a port of the device model of {check["ref"]}')
                )
            else:
                self.driven[index] = state
        self.watch = dict.fromkeys(nodes, '')  # nodes that must not float: queried, or controlling a channel
        self.free, self.used = set(), []
        self._reach(nodes, refs)
        self.used.sort(key=lambda i: (label(graph, self.elements[i]), i))  # results do not depend on the order of parts
        self.always, self.diodes, self.switches, self.junction, self.leak, self.ports = (
            [],
            [],
            [],
            {},
            defaultdict(float),
            {},
        )
        for i in self.used:
            e = self.elements[i]
            part = graph.device(e.ref)[0]
            if part in graph.parts:
                self.pads[part].update(p for p in (*e.pads, *(e.control or {}).get('pads', ())) if p)
            if self.unknown.get(i):
                self._gap([part], '; '.join(f'{e.ref} {name}: {reason}' for name, reason in self.unknown[i].items()))
                continue
            getattr(self, '_' + e.kind.lower())(i, e)
            for name, span in self.spreads.get(i, {}).items():
                spec, said = e.value['behaviours'][name], label(graph, e)
                self.props[part].add(name)
                self.limits[said, name] = dict(
                    ref=part,
                    property=name,
                    of=said,
                    value=[float(f'{v:.6g}') for v in span],
                    basis=described(spec),
                    conditions={c: {**NOMINAL, **mode.get('conditions', {})}[c] for c in spec['depends']},
                )
        for node, amps in self.leak.items():
            self.values['leak', node] = (-amps, 0.0, amps)

    def _node(self, name):
        """The node a mode rail names: a net, or a pin REF.ROLE / REF.PAD (a supply pad with no net, such as a module's
        own regulator output left open: its private node); by role, the solution rests on the pads claim of it."""
        ref = name.rpartition('.')[0]
        if name in self.graph.nodes or self.graph.device(ref)[0] not in self.graph.parts:
            return name
        check = self.graph.pin(name)
        if 'node' not in check or check['status'] == 'fail':
            self.problems.append(check)
            return None
        if check['word'] != 'pad':
            self.pads[self.graph.device(check['ref'])[0]].update(check['pads'])
        return check['node']

    def claims(self):
        """What the solution rests on: a model of every fitted part on a free node that can conduct (graph.inert),
        the pads of the elements used and the electrical properties read."""
        graph = self.graph
        return (
            [
                graph.claim(ref)
                for ref, p in graph.parts.items()
                if p['populated']
                and ref not in graph.devices
                and not graph.inert(ref)
                and self.free & set(p['pads'].values())
            ]
            + [graph.claim(ref, 'pads', pads) for ref, pads in self.pads.items()]
            + [graph.claim(ref, 'electrical', props) for ref, props in self.props.items()]
        )

    def _stated(self, e, states):
        """on, off or None (solved) of a switch element: as the mode states it, else a manual switch's default."""
        stated = next((s for ref, s in states.items() if ref in (e.ref, self.graph.device(e.ref)[0])), None)
        return stated or (_STATES[e.control['default']] if e.control['by'] == 'manual' else None)

    def _reach(self, nodes, refs):
        at = defaultdict(list)
        for i, e in enumerate(self.elements):
            for node in {e.a, e.b} - {None}:
                at[node].append(i)
        queue, taken = list(nodes), set()

        def take(i):
            e = self.elements[i]
            if i in taken or e.kind == 'C' or self.fixed.get(i) == 'off':
                return
            taken.add(i)
            self.used.append(i)
            queue.extend(n for n in (e.a, e.b) if n is not None)
            if e.kind == 'SW' and self.fixed[i] is None and e.control['by'] in ('vgs', 'vbe'):
                queue.extend((e.control['plus'], e.control['minus']))
                for key in ('plus', 'minus'):
                    self.watch.setdefault(e.control[key], f' (it controls {e.ref})')
                for j in at[e.control['plus']]:  # the junction the collector path follows, also between two rails
                    if self.elements[j].ref == e.ref and 'junction' in self.elements[j].tags:
                        take(j)

        for i, e in enumerate(self.elements):
            if e.kind != 'PORT' and (e.ref in refs or self.graph.device(e.ref)[0] in refs):
                take(i)
        while queue:
            node = queue.pop()
            if node in self.free or node in self.rails:
                continue
            if node in self.graph.rails:
                self._gap([], f'rail {node} has no voltage in mode {self.mode}: state it with m.rail({node!r}, volts)')
                continue
            self.free.add(node)
            for i in at[node]:
                take(i)

    def _gap(self, parts, reason, into=None, data=False):
        """Why no value exists, with the remedy. data: a property the device model of the one part does not
        state; such a gap is listed under that part (circuit:part-evidence)."""
        (self.gaps if into is None else into).append(
            dict(parts=list(parts), reason=reason, **({'ref': parts[0]} if data else {}))
        )

    def _limit(self, e, name, value):
        part = self.graph.device(e.ref)[0]
        self.props[part].add(name)
        self.limits[label(self.graph, e), name] = dict(ref=part, property=name, of=label(self.graph, e), value=value)
        return value

    def _r(self, i, e):
        ohms = e.value.get('ohms')
        if ohms is None:
            self.gaps.append(
                dict(
                    parts=[self.graph.device(e.ref)[0]],
                    ref=self.graph.device(e.ref)[0],
                    reason=f'{e.ref}: resistance is not known',
                    state='ohms',
                )
            )
            return
        tol = e.value.get('tol') and self._limit(e, 'tol', e.value['tol'])
        low, nominal, high = self.spreads.get(i, {}).get('ohms', (ohms, ohms, ohms))
        self.values['ohms', i] = (low * (1 - (tol or 0)), nominal, high * (1 + (tol or 0)))
        self.always.append((i, e.a, e.b, ('ohms', i)))

    def _mate(self, i, e):
        self.values['ohms', i] = (0.0, 0.0, 0.0)
        self.always.append((i, e.a, e.b, ('ohms', i)))

    def _d(self, i, e):
        self.diodes.append(i)
        vf = e.value.get('vf')
        if vf is not None:
            self._limit(e, self._vf(e), vf)
            self.values['vf', i] = (
                (vf[0], (vf[0] + vf[1]) / 2, vf[1]) if isinstance(vf, (list, tuple)) else (vf, vf, vf)
            )

    @staticmethod
    def _vf(e):
        return 'body_vf' if 'body' in e.tags else 'vbe' if 'junction' in e.tags else 'vf'

    def _sw(self, i, e):
        by, part = e.control['by'], self.graph.device(e.ref)[0]
        if by == 'vbe' and self.fixed[i] is None:
            self.junction[i] = next(
                j for j in self.used if self.elements[j].ref == e.ref and 'junction' in self.elements[j].tags
            )
        if self.fixed[i] is None and by == 'level':
            self._gap(
                [part],
                f"{e.ref}: the state of its internal switch is not solved: state it with m.state('{part}', 'on' or 'off')",
            )
        else:
            self.switches.append(i)

    def _port(self, i, e):
        graph, name, character = self.graph, label(self.graph, e), e.value['character']
        if character in _IGNORED:
            return
        state = self.driven.get(i, 'released' if character in _INPUTS else None)
        part = graph.device(e.ref)[0]
        if state is None or (state != 'released' and character in _INPUTS):
            self._gap(
                [part],
                f'{name} is {"an" if character in _INPUTS else "a"} {character} port '
                + (
                    f'and cannot be driven {state}: release it'
                    if state
                    else f"whose state mode {self.mode} does not give: state m.drive('{name}', 'high' or 'low') or m.release('{name}')"
                ),
            )
            return
        if state == 'high' and character == 'open_drain':
            state = 'released'
        supply, ground = supplies(graph, e)
        self.ports[name] = dict(node=e.a, state=state, character=character, index=i)

        def reference(high, what):
            node = supply if high else ground
            if node in self.rails or (node is None and not high):
                return node
            self._gap(
                [part],
                f'{name}: {what} needs the voltage of its {"supply" if high else "ground"} port'
                + (
                    f', which is on {node}: state m.rail({node!r}, volts)'
                    if node
                    else f': name it with supply= in port(...) of the device model of {part}'
                ),
            )
            return False

        def needs(limit, form):
            value = e.value.get(limit)
            if value is None:
                kind = graph.device(e.ref)[1].kind
                where = (
                    f'enable_leak_ua= (its largest EN input current, microamps) or enable_pulldown_ohms= in '
                    f'{kind}(...) of {part}, from its datasheet'
                    if limit == 'leak_ua' and kind in _SUPPLIES and graph.role(e) == 'en'
                    else f'{limit}={form} in port(...) of the device model of {part}'
                )
                self._gap([part], f'{name}: {limit} is not stated: state {where}', data=True)
            return value is not None and self._limit(e, limit, value)

        if state == 'released':
            leak = needs('leak_ua', 'microamps')
            if leak is not False:
                self.leak[e.a] += abs(leak) * 1e-6
            pull = e.value.get('pull')
            far = pull and reference(pull[0] == 'up', 'its internal pull')
            if pull and far is not False:
                self.values['port', i] = (self._limit(e, 'pull', pull)[1],) * 3
                self.always.append((i, e.a, far, ('port', i)))
            return
        high = state == 'high'
        limit, far = needs('voh' if high else 'vol', '(volts, at amps)'), reference(high, f'driving {state}')
        if limit is False or far is False:
            return
        rail = self.values['rail', far][1] if far else 0.0
        ohms = (rail - limit[0] if high else limit[0] - rail) / limit[1]
        if ohms < 0:
            self._gap(
                [part],
                f'{name}: {"voh" if high else "vol"} {limit[0]} V lies beyond its rail at {rail} V in mode {self.mode}: '
                'state the limit for this supply voltage',
            )
            return
        bound, short = 'weakest', e.value.get('i_short')
        if (
            self.strong and short and supply in self.rails
        ):  # no stronger than its short-circuit current at the low supply
            ohms, bound = min(ohms, self.values['rail', supply][0] / self._limit(e, 'i_short', short)), 'strongest'
        self.values['port', i] = (ohms,) * 3
        self.always.append((i, e.a, far, ('port', i)))
        self.ports[name].update(ohms=ohms, i_max=e.value.get('i_max'), bound=bound)

    # ---- Part 4: one corner ----

    def _on(self, i, pick, gaps):
        """(ohms, series volts from a to b) of a conducting junction or channel."""
        e = self.elements[i]
        if e.kind == 'D':
            return R_MIN, pick(('vf', i))
        by, part = e.control['by'], self.graph.device(e.ref)[0]
        if by == 'vbe':
            sat = e.value.get('v_sat')
            if sat is None:
                self._gap(
                    [part],
                    f'{e.ref} conducts and vce_sat is not stated: state vce_sat= in its device model',
                    gaps,
                    data=True,
                )
            return R_MIN, e.control['sign'] * (0.0 if sat is None else self._limit(e, 'vce_sat', sat))
        ohms = 0.0 if by == 'manual' else e.value.get('ohms')
        if ohms is None:
            name = 'rds_on' if by == 'vgs' else 'ohms'
            self._gap(
                [part], f'{e.ref} conducts and {name} is not stated: state {name}= in its device model', gaps, data=True
            )
        elif by != 'manual':
            self._limit(e, 'rds_on' if by == 'vgs' else 'ohms', ohms)
        return max(ohms or 0.0, R_MIN), 0.0

    def _islands(self, branches):
        """The free nodes without a connection through these branches to a rail, a driver or a pull."""
        held, joined = set(), defaultdict(set)
        for _, a, b, _, _ in branches:
            if a in self.free and b in self.free:
                joined[a].add(b)
                joined[b].add(a)
            else:
                held.update(n for n in (a, b) if n in self.free)
        queue = list(held)
        while queue:
            for other in joined[queue.pop()] - held:
                held.add(other)
                queue.append(other)
        return self.free - held

    @staticmethod
    def _linear(nodes, fixed, branches, inject):
        """Node voltages: per free node the currents leaving through its branches equal the current injected.
        A branch (index, a, b, siemens, volts) carries siemens * (Va - Vb - volts) from a to b."""
        index = {node: k for k, node in enumerate(nodes)}
        matrix, rhs = [[0.0] * len(nodes) for _ in nodes], [inject.get(node, 0.0) for node in nodes]
        for _, a, b, g, emf in branches:
            for near, far, sign in ((a, b, 1), (b, a, -1)):
                if near in index:
                    row = index[near]
                    matrix[row][row] += g
                    rhs[row] += sign * g * emf
                    if far in index:
                        matrix[row][index[far]] -= g
                    else:
                        rhs[row] += g * fixed[far]
        return {**fixed, **dict(zip(nodes, solve_linear(matrix, rhs)))}

    def _decide(self, state, volts, currents, pick, gaps):
        """The state of each junction and channel that these voltages and currents ask for."""
        after = {}
        for i in self.diodes:
            e = self.elements[i]
            va, vb, part = volts.get(e.a), volts.get(e.b), self.graph.device(e.ref)[0]
            if state[i] == 'on':
                after[i] = 'on' if currents[i] >= -_EPS else 'off'
                continue
            after[i] = 'off'
            if None in (va, vb):
                continue
            two_way, vz = 'bidirectional' in e.tags, e.value.get('vz')
            if vz is not None and max(vb - va, va - vb if two_way else 0.0) >= vz:
                self._gap(
                    [part],
                    f'{e.ref}: the reverse voltage reaches vz {vz} V; breakdown is not solved: state the clamped '
                    'node as a rail of the mode',
                    gaps,
                )
            elif two_way or va - vb <= _EPS:
                continue
            elif ('vf', i) not in self.values:
                name = self._vf(e)
                self._gap(
                    [part],
                    f'{e.ref} is forward biased and {name} is not stated: state {name}=(min, max) in its device model',
                    gaps,
                    data=True,
                )
            elif va - vb > pick(('vf', i)):
                after[i] = 'on'
        for i in self.switches:
            e = self.elements[i]
            c, part = e.control, self.graph.device(e.ref)[0]
            if self.fixed[i]:
                after[i] = self.fixed[i]
            elif c['by'] == 'vbe':
                after[i] = after[self.junction[i]]
                if after[i] == 'on' == state[i]:
                    collector, base, gain = c['sign'] * currents[i], currents[self.junction[i]], c.get('gain')
                    if gain is None:
                        self._gap(
                            [part],
                            f'{e.ref} conducts and hfe_min is not stated: state hfe_min= in its device model',
                            gaps,
                            data=True,
                        )
                    elif not -_EPS <= collector <= self._limit(e, 'hfe_min', gain) * base + _EPS:
                        self._gap(
                            [part],
                            f'{e.ref} is not saturated: collector {collector * 1e3:.3g} mA against base {base * 1e3:.3g} mA '
                            f'times hfe_min {gain}; the linear region is not solved: lower the base resistor',
                            gaps,
                        )
            else:
                plus, minus, low, full = volts.get(c['plus']), volts.get(c['minus']), c.get('threshold'), c.get('on')
                after[i] = 'off'
                if None in (plus, minus):
                    continue
                v = c['sign'] * (plus - minus)
                if low is None or full is None:
                    name = 'vgs_th' if low is None else 'vgs_on'
                    self._gap(
                        [part],
                        f"{e.ref}: {name} is not stated: state {name}= in its device model, or its state with m.state('{part}', ...)",
                        gaps,
                        data=True,
                    )
                    continue
                self._limit(e, 'vgs_th', low)
                self._limit(e, 'vgs_on', full)
                if v >= full:
                    after[i] = 'on'
                elif v >= _low(low):
                    after[i] = 'between'
                    self._gap(
                        [part],
                        f'{e.ref}: Vgs {v:.3g} V lies between the threshold minimum {_low(low)} V and vgs_on {full} V: '
                        'neither off nor fully on. Raise the gate drive, fit a part with a lower vgs_on, or state '
                        'rds_on at this drive (vgs_on=) in its device model',
                        gaps,
                    )
        return after

    def corner(self, chosen):
        """One corner, chosen: {quantity: 0 (low) or 2 (high)}, the rest nominal. Gives {volts {node: V} of the
        rails and the nodes that are held, currents {element index: A from a to b}, states {index}, floating
        (free nodes nothing conducting holds), gaps, network (the nodes solved, the branches): what thevenin() reads}."""
        pick = lambda key: self.values[key][chosen.get(key, 1)]
        fixed = {None: 0.0, **{net: pick(('rail', net)) for net in self.rails}}
        inject = {node: pick(('leak', node)) for node in self.leak}
        state = {i: self.fixed.get(i) or 'off' for i in (*self.diodes, *self.switches)}
        for _ in range(ROUNDS):
            gaps = []
            branches = [(i, a, b, 1 / max(pick(key), R_MIN), 0.0) for i, a, b, key in self.always]
            for i in state:
                if state[i] == 'on':
                    ohms, emf = self._on(i, pick, gaps)
                    branches.append((i, self.elements[i].a, self.elements[i].b, 1 / ohms, emf))
            floating = self._islands(branches)
            weak = [
                (i, self.elements[i].a, self.elements[i].b, G_OFF, 0.0)
                for i in state
                if state[i] != 'on' and {self.elements[i].a, self.elements[i].b} & floating
            ]
            lost = self._islands(branches + weak)
            volts = self._linear([n for n in sorted(self.free) if n not in lost], fixed, branches + weak, inject)
            currents = {
                i: g * (volts[a] - volts[b] - emf) if a in volts and b in volts else 0.0 for i, a, b, g, emf in branches
            }
            after = self._decide(state, volts, currents, pick, gaps)
            if after == state:
                return dict(
                    volts={n: v for n, v in volts.items() if n is not None and n not in floating},
                    currents=currents,
                    states=state,
                    floating=floating,
                    gaps=gaps,
                    network=([n for n in sorted(self.free) if n not in lost], branches + weak),
                )
            state = after
        return dict(
            states={},
            gaps=[
                dict(
                    parts=[],
                    reason=(
                        f'the junction and channel states do not settle within {ROUNDS} rounds in mode {self.mode}: state the state of a '
                        'switch with m.state(ref, ...)'
                    ),
                )
            ],
        )

    def thevenin(self, network, node):
        """The resistance a node sees in one solved corner (its settled states): its voltage under a 1 A test current
        with every rail, source and leakage at zero. 0 at a rail, None at a node nothing holds."""
        held, branches = network
        if node not in held:
            return 0.0 if node in self.rails else None
        zero = dict.fromkeys((None, *self.rails), 0.0)
        return self._linear(held, zero, [(i, a, b, g, 0.0) for i, a, b, g, _ in branches], {node: 1.0})[node]
