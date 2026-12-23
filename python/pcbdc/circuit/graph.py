# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The wiring fact, and the conduction graph on which part, wiring and intent are compared.

A Netlist says which pad is on which net, for one board and one population variant, and what is fitted at each
reference. It is built from a Board or from a compiled design and is all that evaluation needs: it carries the
device model of each reference alongside. Graph(netlist) is its conduction graph. Nodes are nets; an unbound pad is
a private node REF.PAD. The elements are those of the device fitted at each populated reference (kinds.py). A path
carries current from its first node to its last, may start and end at a rail and never passes through one; rails
that mates join (a system) are one rail.

Contracts are written in the primitives of the graph. Each returns a check {what, status: pass | fail | unverified,
...} that is row evidence as it stands, and is unverified where it rests on part data nobody reviewed. Endpoints and
expected nets are arguments: nothing here reads a device's own connections to decide what was expected.

    graph = Graph(board.circuit.netlist())                # or Graph(Netlist.from_design('bundle/design.json'))
    graph.on_net('Q1', 'd', 'LOAD_EN')                    # {what: 'on_net', ref: 'Q1', role: 'd', status: 'pass', ...}
    graph.conducts('LOAD_EN', 'GND', states={'Q1': 'on'}, only='Q1')
    graph.blocks('LOAD_EN', 'GND', states={'Q1': 'off'}, through='Q1')
    graph.resistance('LOAD_EN', '3V3', min_ohm=4.7e3)     # the resistor network between two nodes, reduced exactly

Parts
  1. The netlist: part, Netlist (from_board, from_design, with_wiring, to_intent, sha256)
  2. Reading a board or a compiled design: fitted identity, position and outline, rails
  3. Element and Graph: building the graph (add, insert), rails, devices and their claims
  4. Where a role is: terminal, pin, on_net, among, meet, unfitted
  5. What sits on a node: pads_on, ports_on, capacitance, load
  6. Paths: reach, conducts, blocks, cut, resistance
  7. Checks: their status and their words (worst, settle, describe, placed, si); solve_linear
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import itertools
import json
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Self, TypeAlias

from pcbdc.board import DesignError
from pcbdc.circuit.devices import claim, dump, given, load, resolve
from pcbdc.circuit.kinds import default_device, idle_paths, link
from pcbdc.circuit.spec import KINDS
from pcbdc.project import assignment

if TYPE_CHECKING:
    from pcbdc.board import Board, PinRef, Rect, Report
    from pcbdc.circuit.devices import Device

Check: TypeAlias = dict[str, Any]  # what a graph primitive returns: {what, status: pass | fail | unverified, ...}
Names: TypeAlias = str | Iterable[str]  # one reference or kind, or several (through=, only=, avoid=)

RANK = {'pass': 0, 'unverified': 1, 'fail': 2}
SEARCH_LIMIT = 50000  # steps tried when the paths under `through` have to be enumerated
_STATES = dict(on='on', closed='on', off='off', open='off')
_SURE, _ANY = ('yes',), ('yes', 'maybe')


# ---- Part 1: the netlist: the wiring fact, and all that evaluation needs ----


def part(
    value: str,
    pads: Mapping[str | int, str | None],
    *,
    footprint: str = '',
    side: str = 'F',
    population: str | None = None,
    populated: bool = True,
    fitted: Report | None = None,
    box: Rect | None = None,
    package: Report | None = None,
    rotations: Sequence[float] | None = None,
    body: Report | None = None,
) -> Report:
    """One part of a netlist. pads: {pad number: net name, or None when unbound}. populated: fitted in this
    variant and not DNP. fitted: {manufacturer, mpn, lcsc, origin} or None. box: (x0, y0, x1, y1) mm that
    bounds its position, None when the source does not fix it; rotations: the angles in degrees it may take
    there (None: not fixed). package: {height_mm, source} when declared. body: {box: (x0, y0, x1, y1) mm in the
    footprint frame, source: 'package body' | 'courtyard'} of its outline, when known."""
    return dict(
        value=value,
        footprint=footprint,
        side=side,
        population=population,
        populated=populated,
        fitted=fitted,
        pads={str(pad): net for pad, net in pads.items()},
        box=box,
        package=package,
        rotations=rotations,
        body=body,
    )


class Netlist:
    """board, stage (source | compiled | swapped), variant, dnp, parts {ref: part()}, rails {net: supply |
    ground}, series (references declared with Board.series), devices {ref: Device}, variants (the board's
    assemblies), sha256 and wiring: None when the pads are the board source's, else the compiled design they
    are from {semantic_hash, path, sha256 (of a file)} and, after with_wiring, what differs from the source.
    declarations {evaluator key: [items]}: what the evaluation input brings besides the board's intent (the fit
    of a substituted part, options.substitute); evaluate() adds them to the intent. options {name: declaration}: the
    build options of the board (options.py); option: the one this netlist is configured in, None before that."""

    def __init__(
        self,
        board: str,
        parts: dict[str, Report],
        *,
        rails: Mapping[str, str] | None = None,
        series: Iterable[str] = (),
        devices: Mapping[str, Device] | None = None,
        stage: str = 'source',
        variant: str | None = None,
        dnp: Iterable[str] = (),
        variants: Iterable[str] = (),
        selections_sha256: str | None = None,
        wiring: Report | None = None,
        declarations: Mapping[str, list[Report]] | None = None,
        options: Mapping[str, Report] | None = None,
        option: str | None = None,
    ) -> None:
        self.board, self.parts, self.stage, self.variant = board, parts, stage, variant
        self.rails, self.series, self.devices = dict(rails or {}), sorted(series), dict(devices or {})
        self.dnp, self.variants, self.selections_sha256 = sorted(dnp), list(variants), selections_sha256
        self.wiring, self.declarations = wiring, dict(declarations or {})
        self.options, self.option = copy.deepcopy(dict(options or {})), option

    @classmethod
    def from_board(
        cls,
        board: Board,
        devices: Mapping[str, Device] | None = None,
        *,
        variant: str | None = None,
        dnp: Collection[str] = (),
        selections: Report | None = None,
    ) -> Self:
        """The source netlist. devices: {ref: Device} declared on the board; they come before the device of
        the part library (Part.device) and the symmetric default of a Part's kind. selections: the project's
        selection database (report runs only); it then decides the fitted identities."""
        registry = getattr(board, '_functions', None)
        instances = registry.instances if registry else {}
        parts, found, supply, ground = {}, {}, set(), set()
        for ref, c in board.components.items():
            pads = {pin.number: getattr(c.connections.get(name), 'name', None) for name, pin in c.pin_map.items()}
            parts[ref] = part(
                c.value,
                pads,
                footprint=c.footprint,
                side=c.side,
                population=c.population,
                populated=c.population in (None, variant) and ref not in dnp,
                fitted=_fitted(c.procurement, selections, board.name, ref),
                box=_box(c.placement),
                package=_package(board.physical['packages'], ref),
                rotations=_rotations(c.placement),
                body=_body(board.physical['packages'], ref),
            )
            model = instances[ref].part if ref in instances else None
            device = (devices or {}).get(ref) or (model and (model.device or default_device(model.kind, model.pads)))
            if device:
                found[ref] = device

        def net_at(ref, pin):
            c = board.components.get(ref)
            return c and parts[ref]['pads'].get(c.pin_map[pin].number if pin in c.pin_map else pin)

        for net in board.nets.values():
            if net.rail is not None:
                supply.add(net.name)
                ground.add(net.rail.reference)
        for instance in instances.values():
            for name, port in instance.ports.items():
                for signal, bits in port.function.bits.items() if name not in instance.unused_ports else ():
                    side = dict(power=supply, ground=ground).get(port.function.direction(signal))
                    if side is not None:
                        side.update(parts[instance.ref]['pads'][pad] for group in bits for pad in group)
        supply.update(board.placement_intent['rails'], _power_rails(board.intent, net_at))
        return cls(
            board.name,
            parts,
            rails=_rails(supply, ground),
            series=registry.series if registry else (),
            devices=found,
            variant=variant,
            dnp=dnp,
            variants=board.assemblies,
            selections_sha256=_digest(selections),
            options=_options(board.intent),
        )

    @classmethod
    def from_design(
        cls,
        data: Report | str | Path,
        devices: Mapping[str, Device] | None = None,
        *,
        variant: str | None = None,
        dnp: Collection[str] = (),
        selections: Report | None = None,
    ) -> Self:
        """The netlist of a compiled design (the dict, its design.json or its bundle directory), after pin
        swaps if any. Devices, rails and variants are those the board serialised (to_intent); `devices` adds
        to them. Without that record the rails are Net.rail and the power tree only."""
        data, wiring = _design(data)
        intent = json.loads(data.get('intent_json') or '{}')
        packages = json.loads(data.get('physical_json') or '{}').get('packages', {})
        names, parts, numbers = [n['name'] for n in data['nets']], {}, {}
        for c in data['components']:
            meta = json.loads(c['metadata_json'])
            numbers[c['reference']] = {name: pin['number'] for name, pin in meta['pins'].items()}
            pads = {pin['number']: None for pin in meta['pins'].values()}
            for pad in reversed(data['pads'][c['first_pad'] : c['first_pad'] + c['pad_count']]):
                if pad['number'] in pads and pad['net'] >= 0:
                    pads[pad['number']] = names[pad['net']]
            points = [(p['x'] / 1e6, p['y'] / 1e6) for p in c['domain']['points']]
            known = c['domain']['kind'] in ('Fixed', 'Region', 'Segment', 'Edge')
            parts[c['reference']] = part(
                c['value'],
                pads,
                footprint=c['footprint'],
                side='B' if c['pose']['bottom'] else 'F',
                population=meta['population'],
                populated=meta['population'] in (None, variant) and c['reference'] not in dnp,
                fitted=_fitted(meta['procurement'], selections, data['name'], c['reference']),
                box=_bounds(points) if known else None,
                package=_package(packages, c['reference']),
                rotations=[r / 1e6 for r in c['domain']['rotations_udeg']]
                if c['domain']['kind'] in ('Fixed', 'Region', 'Segment')
                else None,
                body=_body(packages, c['reference'], c.get('courtyard', ())),
            )
        record = intent.get('circuit_netlist', {})
        if 'rails' in record:
            rails = record['rails']
        else:
            railed = [net for net in (json.loads(n['metadata_json']) for n in data['nets']) if net.get('rail')]
            tree = _power_rails(
                intent, lambda ref, pin: parts.get(ref, {}).get('pads', {}).get(numbers.get(ref, {}).get(pin, pin))
            )
            rails = _rails({net['name'] for net in railed} | tree, {net['rail']['reference'] for net in railed})
        populations = sorted({p['population'] for p in parts.values()} - {None})
        return cls(
            data['name'],
            parts,
            rails=rails,
            series=intent.get('functions', {}).get('series', ()),
            devices={**load(intent.get('circuit_devices', {})), **(devices or {})},
            stage='swapped' if json.loads(data.get('provenance_json') or '{}').get('pin_swaps') else 'compiled',
            variant=variant,
            dnp=dnp,
            variants=record.get('variants', populations),
            selections_sha256=_digest(selections),
            wiring=wiring,
            options=_options(intent),
        )

    def with_wiring(self, design: Report | str | Path) -> Netlist:
        """This netlist of a board on the pads of a compiled or routed design of the same board (the dict, its
        design.json or its bundle directory), after its pin swaps: the parts and their nets are the design's;
        devices, rails, series parts, variants and fitted identities stay the board's. For a board that adopts
        circuit declarations after it was compiled. wiring records the design, the references only one side
        has (only_board, only_design) and the pads whose net differs from the source (moved)."""
        wired = Netlist.from_design(design, variant=self.variant, dnp=self.dnp)
        if wired.board != self.board:
            raise DesignError(f'Wiring of board {self.board} asked from a design of {wired.board}')
        both = [ref for ref in wired.parts if ref in self.parts]
        for ref in both:
            wired.parts[ref]['fitted'] = self.parts[ref]['fitted']
        wired.rails, wired.series, wired.devices = dict(self.rails), list(self.series), dict(self.devices)
        wired.variants, wired.selections_sha256, wired.options = (
            list(self.variants),
            self.selections_sha256,
            copy.deepcopy(self.options),
        )
        wired.wiring.update(
            only_board=sorted(set(self.parts) - set(wired.parts)),
            only_design=sorted(set(wired.parts) - set(self.parts)),
            moved=sorted(
                f'{ref}.{pad}'
                for ref in both
                for pad, net in wired.parts[ref]['pads'].items()
                if self.parts[ref]['pads'].get(pad) != net
            ),
        )
        return wired

    def to_intent(self) -> Report:
        """What a board that declares circuit checks adds to its intent, so that from_design gives the same
        netlist: the devices, and the rails and variants the compiled design does not carry."""
        return dict(
            circuit_devices=dump(self.devices),
            circuit_netlist=dict(rails=dict(self.rails), variants=list(self.variants)),
        )

    def to_dict(self) -> Report:
        """The wiring as plain data: everything the conduction graph depends on except the devices."""
        keep = ('value', 'footprint', 'side', 'population', 'populated', 'fitted', 'pads')
        return dict(
            board=self.board,
            variant=self.variant,
            dnp=self.dnp,
            rails=self.rails,
            series=self.series,
            parts={ref: {k: p[k] for k in keep} for ref, p in self.parts.items()},
            **given(option=self.option),
        )

    @property
    def sha256(self) -> str:
        """Digest of to_dict(): equal for the source and the compiled netlist of one board."""
        return _digest(self.to_dict())

    def copy(self) -> Self:
        return copy.deepcopy(self)


# ---- Part 2: reading a board or a compiled design ----


def _identity(row):
    found = {k: row[k] for k in ('manufacturer', 'mpn', 'lcsc') if row.get(k)}
    return found if 'mpn' in found or 'lcsc' in found else None


def _fitted(procurement, selections, board, ref):
    """Fitted identity: the project's selection when a report run supplies one, else the source's sourcing.
    A selection that disagrees with the source decides and keeps the source's identity under 'source'."""
    declared = _identity(procurement)
    row = assignment(selections, board, ref, None) if selections else None
    chosen = _identity(selections.get('parts', {}).get(row.get('part'), row)) if row else None
    if chosen is None:
        return declared and dict(declared, origin='source')
    differs = declared and any(declared[k] != chosen[k] for k in ('mpn', 'lcsc') if k in declared and k in chosen)
    return dict(chosen, origin='selections', **({'source': declared} if differs else {}))


def _bounds(points):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def _box(placement):
    kind = type(placement).__name__
    if kind == 'At':
        return _bounds([(placement.x, placement.y)])
    if kind == 'InRegion':
        return _bounds([placement.rect[:2], placement.rect[2:]])
    return _bounds([placement.start, placement.end]) if kind == 'OnSegment' else None


def _rotations(placement):
    kind = type(placement).__name__
    return (
        [placement.rotation]
        if kind == 'At'
        else list(placement.rotations)
        if kind in ('InRegion', 'OnSegment')
        else None
    )


def _package(packages, ref):
    geometry = packages.get(ref) or {}
    return dict(height_mm=geometry['height_mm'], source=geometry['source']) if geometry.get('height_mm') else None


def _body(packages, ref, courtyard=()):
    """The outline of a part in its footprint frame: the declared package body, else the courtyard of a compiled
    footprint (nm vertices)."""
    points = (packages.get(ref) or {}).get('body')
    if points:
        return dict(box=_bounds(points), source='package body')
    points = [(v['x'] / 1e6, v['y'] / 1e6) for contour in courtyard for v in contour['vertices']]
    return dict(box=_bounds(points), source='courtyard') if points else None


def _power_rails(intent, net_at):
    """Nets of power-tree sources and converter outputs."""
    power = intent.get('power') or {}
    pins = [s['pin'].rsplit('.', 1) for s in power.get('sources', [])]
    pins += [(c['ref'], c['output']) for c in power.get('converters', [])]
    return {net_at(ref, pin) for ref, pin in pins}


def _rails(supply, ground):
    """{net: supply | ground}; a net declared both ways is a ground."""
    return {net: 'ground' if net in ground else 'supply' for net in sorted(supply | ground, key=str) if net}


def _design(design):
    """(compiled design, where it is from) of the dict, its design.json or its bundle directory."""
    if isinstance(design, dict):
        return design, dict(semantic_hash=design.get('semantic_hash'))
    path = Path(design)
    path = path / 'design.json' if path.is_dir() else path
    content = path.read_bytes()
    data = json.loads(content)
    return data, dict(
        semantic_hash=data.get('semantic_hash'), path=str(path), sha256=hashlib.sha256(content).hexdigest()
    )


def _options(intent):
    """{name: declaration} of the build options an intent declares (options.option)."""
    return {item['name']: item for item in intent.get('circuit_options', ()) if 'name' in item}


def _digest(value):
    if value is None:
        return None
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# ---- Part 3: Element and Graph ----


class Element(NamedTuple):
    ref: str  # its device: REF, or REF.MEMBER in an array; in a system under the instance path
    kind: str  # R, C, D, SW, PORT or MATE
    a: str  # node; anode of a D, + of a polarised C
    b: str | None  # node; cathode of a D; None for a PORT
    pads: tuple  # (pad at a, pad at b)
    value: dict  # R: ohms, tol, i_max; C: farads; D: vf, ...; SW: ohms when on; PORT: its limits; at the nominal
    # conditions, with behaviours {property: behaviour} where it has some (devices.py)
    tags: tuple  # body, junction, internal, pass, polarised, bidirectional, a diode style
    control: dict | None  # SW: {by: vgs | vbe | manual | level, plus, minus (nodes), pads, ...}


class Graph:
    """netlists {instance path: Netlist}, parts {ref: part, its pads -> node}, devices {ref: Device}, rails
    {node: supply | ground}, nodes, private (the nodes of unbound pads) and elements. One board: Graph(netlist).
    A system adds each instance under its path (add) and its mated contacts as MATE elements (insert)."""

    def __init__(self, netlist: Netlist | None = None) -> None:
        self.netlists, self.parts, self.devices, self.rails = {}, {}, {}, {}
        self.nodes, self.private, self.elements = set(), set(), []
        self._at, self._keys, self._owner, self._used, self._joined = defaultdict(list), [], {}, defaultdict(set), {}
        self._groups = {}
        self._idle = []  # (part ref, kind, anode node, cathode node): body diodes a supply's model says nothing about
        if netlist is not None:
            self.add(netlist)

    @property
    def netlist(self) -> Netlist:
        """The netlist of a single-board graph."""
        return self.netlists['']

    def add(self, netlist: Netlist, path: str = '') -> None:
        """A board's parts and elements under an instance path: '' for a board on its own, A/panel in a system."""
        prefix = path + '/' if path else ''
        self.netlists[path] = netlist
        self.rails.update({prefix + net: kind for net, kind in netlist.rails.items()})
        self.nodes.update(self.rails)
        for ref, part in netlist.parts.items():
            name = prefix + ref
            nodes = {pad: prefix + net if net else f'{name}.{pad}' for pad, net in part['pads'].items()}
            self.parts[name] = dict(part, pads=nodes)
            self.nodes.update(nodes.values())
            self.private.update(node for pad, node in nodes.items() if not part['pads'][pad])
            device = netlist.devices.get(ref)
            if not part['populated']:
                continue
            if ref in netlist.series and len(nodes) == 2:
                device = device or link(*nodes)
                first, second = (self._root(node) for node in nodes.values())
                if first != second:
                    self._joined[first] = second
            if device is None:
                continue
            self.devices[name] = device

            def at(pad):
                node = nodes.get(pad, f'{name}.{pad}')
                if pad not in nodes:
                    self.private.add(node)
                return node

            for member, d in device.members().items():
                owner = f'{name}.{member}' if member else name
                self._owner[owner] = name
                for pads in d.roles.values():
                    for p, q in zip(pads, pads[1:]):
                        if at(p) != at(q):
                            self.insert(
                                Element(owner, 'R', at(p), at(q), (p, q), {'ohms': 0.0}, ('internal',), None),
                                name,
                                d.kind,
                            )
                if d.props.get('body_diode') is None:
                    self._idle += [(name, d.kind, at(d.roles[a][0]), at(d.roles[k][0])) for a, k in idle_paths(d)]
                for kind, a, b, value, tags, control in KINDS[d.kind].elements(d, part['value']):
                    pa, pb = d.roles[a][0], None if b is None else d.roles[b][0]
                    if control:
                        poles = {key: d.roles[control[key]][0] for key in ('plus', 'minus') if key in control}
                        control = dict(
                            control, pads=tuple(poles.values()), **{key: at(pad) for key, pad in poles.items()}
                        )
                    self.insert(
                        Element(
                            owner,
                            kind,
                            at(pa),
                            None if pb is None else at(pb),
                            (pa, pb),
                            resolve(value, {})[0],
                            tuple(tags),
                            control,
                        ),
                        name,
                        d.kind,
                    )

    def insert(self, element: Element, *names: str) -> None:
        """One element. names: what it answers to in through=, only=, avoid= and states= besides its ref and
        its kind (the graph gives a device's elements the part reference and the device kind)."""
        index, owner = len(self.elements), self._owner.get(element.ref)
        if element.kind == 'MATE' and {element.a, element.b} <= self.rails.keys():
            self._mate_rails(element.a, element.b)
        self.elements.append(element)
        self._keys.append((element.ref, *names, element.kind))
        self.nodes.update(node for node in (element.a, element.b) if node is not None)
        if element.kind != 'PORT':
            self._at[element.a].append((index, element.b, True))
            self._at[element.b].append((index, element.a, False))
            if owner:
                self._used[owner].update((*element.pads, *(element.control or {}).get('pads', ())))

    def _mate_rails(self, a, b):
        """Two rails mated with each other are one rail (a ground if either is)."""
        kind = 'ground' if 'ground' in (self.rails.get(a), self.rails.get(b)) else 'supply'
        group = self.group(a) | self.group(b)
        for node in group:
            self.rails[node], self._groups[node] = kind, group

    def group(self, node: str) -> frozenset[str]:
        """The rail a node is part of as a set of nodes: a rail of one board with the rails of other boards that
        mates join it to (a system), else the node alone. A path may pass through the rails of its ends' groups."""
        return self._groups.get(node, frozenset((node,)))

    def _passable(self, *ends, q=None):
        """The rails a path between these ends may pass through: the members of their groups; with q.rails
        (blocks(via_rails=True)) every supply rail as well, never a ground."""
        ends = frozenset().union(*(self.group(node) for node in ends))
        return ends | self._supplies() if q is not None and q.rails else ends

    def _supplies(self):
        return frozenset(node for node, kind in self.rails.items() if kind != 'ground')

    def _root(self, node):
        while node in self._joined:
            node = self._joined[node]
        return node

    def logical(self, net: str) -> list[str]:
        """The nets joined with `net` through declared series parts, itself included."""
        root = self._root(net)
        return sorted({n for n in (net, *self._joined, *self._joined.values()) if self._root(n) == root})

    def device(self, ref: str) -> tuple[str, Device | None]:
        """(part reference, device) of a reference or of an array member REF.MEMBER. The device is None where
        the part has no model or is not fitted."""
        part = self._owner.get(ref, ref)
        device = self.devices.get(part)
        return part, device.members()[ref[len(part) + 1 :]] if device and part != ref else device

    def claim(self, ref: str, name: str = 'pads', uses: Iterable[str] | None = None) -> Check:
        """devices.claim for the device model at a reference and the part fitted there."""
        part = self._owner.get(ref, ref)
        return claim(part, self.devices.get(part), self.parts[part]['fitted'], name, uses)

    def _claims(self, used):
        """The pads claims behind (element ref, pads) pairs: per part, for the pads used."""
        pads = defaultdict(set)
        for ref, some in used:
            if ref in self._owner:
                pads[self._owner[ref]].update(some)
        return [self.claim(ref, 'pads', some) for ref, some in pads.items()]

    def inert(self, ref: str) -> bool:
        """True for a part with all its pads on one node (one pad: a test point, a land, a mounting pad): it cannot
        carry current, so nothing rests on a model of it."""
        return len(set(self.parts[ref]['pads'].values())) < 2

    def _unmodelled(self, names):
        """Claims of the named parts that are fitted without a device model: nothing is known through them."""
        return [
            self.claim(ref)
            for ref in dict.fromkeys(names)
            if ref in self.parts and self.parts[ref]['populated'] and ref not in self.devices
        ]

    # ---- Part 4: where a role is: role -> pads (part fact) -> node (wiring fact) ----
    # The expected net is the caller's (intent).

    def terminal(self, ref: str, role: str) -> Check:
        """The pads of a role, or one pad by its number, with their node and the pads claim they rest on."""
        part, device = self.device(ref)
        check, record = dict(what='terminal', ref=ref, role=role), self.parts.get(part)
        if record is None or not record['populated']:
            return dict(check, status='fail', reason=f'{ref} is not {"fitted" if record else "a part of the board"}')
        if device is not None and role in device.roles:
            pads, claims = device.roles[role], [self.claim(ref, 'pads', device.roles[role])]
            check.update(word=(KINDS[device.kind].roles or {}).get(role, role), claim=claims[0]['status'])
        elif role in record['pads']:
            pads, claims = (role,), []
            check.update(word='pad')
        elif device is None:
            return settle(check, [self.claim(ref)])
        else:
            return dict(check, status='fail', reason=f'{ref} ({device.kind}) has no role or pad {role}')
        nodes = [record['pads'].get(pad, f'{part}.{pad}') for pad in pads]
        check.update(pads=list(pads), node=nodes[0], net=None if nodes[0] in self.private else nodes[0])
        if len(set(nodes)) > 1:
            return dict(
                check,
                status='fail',
                reason=f'{_role(ref, check["word"], pads)} is on different nets: {", ".join(nodes)}',
            )
        return settle(check, claims)

    def pin(self, pin: PinRef) -> Check:
        """terminal() of 'REF.ROLE' or 'REF.PAD'; its node is an endpoint for the path primitives."""
        ref, _, role = pin.rpartition('.')
        return self.terminal(ref, role)

    def on_net(self, ref: str, role: str, net: str | None, *, label: str | None = None) -> Check:
        """Pass iff the role's pads are on `net` (None: on no net at all). label: what the net is to the caller
        ('the common node'), said before its name. A failure names the role of the same device found on `net`."""
        check = dict(self.terminal(ref, role), what='on_net', expected=net, **given(label=label))
        if check['status'] == 'fail' or 'node' not in check or check['net'] == net:
            return check
        part, device = self.device(ref)
        reason = placed(check)
        found = (
            next(
                (
                    r
                    for r, pads in device.roles.items()
                    if r != role and any(self.parts[part]['pads'].get(pad) == net for pad in pads)
                ),
                None,
            )
            if device and net
            else None
        )
        if found:
            word = (KINDS[device.kind].roles or {}).get(found, found)
            check.update(found_on_expected=found, found_pads=list(device.roles[found]))
            reason += f'; {word} ({pads_text(device.roles[found])}) is on {net}'
        return dict({k: v for k, v in check.items() if k != 'unverified'}, status='fail', reason=reason)

    def among(self, ref: str, roles: Sequence[str], net: str | None) -> Check:
        """Pass iff one of the roles of the device is on `net`: the on_net check of that role (of the only role,
        whatever it finds). A failure says where each of the roles is."""
        checks = [self.on_net(ref, role, net) for role in roles]
        held = next((c for c in checks if c['status'] != 'fail'), checks[0] if len(checks) == 1 else None)
        if held is not None:
            return held
        found = '; '.join(
            f'{c["word"]} ({pads_text(c["pads"])}) is {_where(c)}' if 'pads' in c else c['reason'] for c in checks
        )
        return dict(
            what='among',
            ref=ref,
            roles=list(roles),
            expected=net,
            status='fail',
            reason=f'{ref} has none of {", ".join(roles)} on {net}: {found}',
        )

    def meet(
        self, pins: Sequence[PinRef], *, apart: Collection[str] = (), label: str = 'the common node'
    ) -> list[Check]:
        """One on_net check per role 'REF.ROLE' against the node the roles have to share: where the first of them
        is that is on a net and on none of `apart` (the nets they must not join). Without such a node: the
        terminals that have none, or one failing check."""
        ends = [self.pin(pin) for pin in pins]
        node = next((end['net'] for end in ends if end.get('net') and end['net'] not in apart), None)
        if node is not None:
            return [self.on_net(*pin.rpartition('.')[::2], node, label=label) for pin in pins]
        return [end for end in ends if 'node' not in end] or [
            dict(
                what='meet',
                pins=list(pins),
                apart=list(apart),
                status='fail',
                reason=f'{" and ".join(pins)} share no node apart from {", ".join(apart)}: '
                + '; '.join(placed(end) for end in ends),
            )
        ]

    def unfitted(self, ref: str) -> Check:
        """Pass iff the part is on the board and not fitted: unpopulated in this variant, or DNP."""
        record, check = self.parts.get(ref), dict(what='unfitted', ref=ref)
        if record is None or record['populated']:
            return dict(check, status='fail', reason=f'{ref} is {"fitted" if record else "not a part of the board"}')
        return dict(check, status='pass')

    # ---- Part 5: what sits on a node ----

    def role(self, element: Element) -> str:
        """The role of its device that an element's first pad belongs to (a port's name, a contact)."""
        return next(role for role, pads in self.device(element.ref)[1].roles.items() if element.pads[0] in pads)

    def pads_on(self, node: str) -> list[tuple[str, str]]:
        """(ref, pad) of every pad of a fitted part on a node."""
        return [
            (ref, pad)
            for ref, part in self.parts.items()
            if part['populated']
            for pad, at in part['pads'].items()
            if at == node
        ]

    def ports_on(self, node: str) -> list[tuple[str, str, dict[str, Any]]]:
        """(ref, port or contact, its limits) of every device port with a pad on a node."""
        return [(e.ref, self.role(e), e.value) for e in self.elements if e.kind == 'PORT' and e.a == node]

    def capacitance(self, a: str, b: str, *, min_farads: float | None = None, max_farads: float | None = None) -> Check:
        """The capacitors (device kind capacitor) fitted directly between two nodes, in parallel: `farads`, the
        `parts` and the `values` of each. Fail without one or with a sum outside min_farads..max_farads;
        unverified, without a sum, when one of them has no known capacitance."""
        check = dict(what='capacitance', a=a, b=b, **given(min_farads=min_farads, max_farads=max_farads))
        found = [
            e
            for e, keys in zip(self.elements, self._keys)
            if e.kind == 'C' and 'capacitor' in keys and {e.a, e.b} == {a, b}
        ]
        if not found:
            return dict(check, status='fail', reason=f'no capacitor between {a} and {b}')
        check.update(
            parts=sorted({e.ref for e in found}),
            values={e.ref: e.value.get('farads') and float(f'{e.value["farads"]:.9g}') for e in found},
        )
        unknown = [
            dict(ref=ref, reason=f'{ref}: capacitance is not known', state='farads')
            for ref, farads in check['values'].items()
            if farads is None
        ]
        if unknown:
            return settle(check, gaps=unknown)
        check['farads'] = farads = float(f'{sum(check["values"].values()):.9g}')
        if (min_farads is not None and farads < min_farads) or (max_farads is not None and farads > max_farads):
            bound = (
                f'less than {si(min_farads, "F")}'
                if min_farads is not None and farads < min_farads
                else f'more than {si(max_farads, "F")}'
            )
            return dict(
                check,
                status='fail',
                reason=f'{a} to {b} is {si(farads, "F")} through {", ".join(check["parts"])}, {bound}',
            )
        return settle(check, self._claims((e.ref, e.pads) for e in found))

    def load(self, node: str, *, stated: float = 0.0) -> Check:
        """The capacitance an edge on a node charges: capacitors from it to any node, the gate of a MOSFET (its total
        gate charge qg over the drive it is stated at, else ciss) and its drain (coss), a diode junction (cj), the
        pin of a port (c_in), plus `stated` farads (traces, a cable). `farads`, and `values` {element: farads}.
        Unverified, without a sum, where an element there states no capacitance or a fitted part with a pad there
        has no model; the reason names the property. Miller multiplication enters through qg only."""
        values, gaps, used, claims = {}, [], [], []

        def take(e, name, word, pads, farads, where):
            part = self._owner.get(e.ref, e.ref)
            if farads is None:
                gaps.append(dict(ref=part, reason=f'{word}: {name} is not stated: state {name}= {where}'))
                return
            values[word] = float(f'{farads:.9g}')
            used.append((e.ref, pads))
            if name != 'farads':
                claims.append(self.claim(part, 'electrical', [name]))

        for e in self.elements:
            control = e.control or {}
            if e.kind == 'C' and node in (e.a, e.b) and e.a != e.b:
                take(e, 'farads', e.ref, e.pads, e.value.get('farads'), 'in its device model')
            elif e.kind == 'SW' and control.get('by') == 'vgs' and control['plus'] == node:
                qg = e.value.get('qg')
                take(
                    e,
                    'qg' if qg else 'ciss',
                    f'{e.ref} gate',
                    control['pads'][:1],
                    qg[0] / qg[1] if qg else e.value.get('ciss'),
                    'or qg=(coulombs, at volts) in its device model',
                )
            elif e.kind == 'SW' and control.get('by') == 'vgs' and e.b == node:
                take(e, 'coss', f'{e.ref} drain', e.pads[1:], e.value.get('coss'), 'in its device model')
            elif e.kind == 'D' and node in (e.a, e.b) and not {'body', 'junction'} & set(e.tags):
                take(e, 'cj', e.ref, e.pads, e.value.get('cj'), 'in its device model')
            elif (
                e.kind == 'PORT'
                and e.a == node
                and e.value.get('character') not in ('supply', 'ground', 'nc', 'contact')
            ):
                take(
                    e,
                    'c_in',
                    f'{e.ref}.{self.role(e)}',
                    e.pads[:1],
                    e.value.get('c_in'),
                    f'in port(...) of the device model of {self._owner.get(e.ref, e.ref)}',
                )
        check = dict(what='load', node=node, stated=stated, values=values)
        blind = self._unmodelled(ref for ref, _ in self.pads_on(node) if not self.inert(ref))
        if gaps or blind or not (values or stated):
            return settle(
                check,
                blind,
                gaps
                or (
                    []
                    if blind
                    else [
                        dict(reason=f'no capacitance is known on {node}: state it with m.capacitance({node!r}, farads)')
                    ]
                ),
            )
        check['farads'] = float(f'{sum(values.values()) + stated:.9g}')
        return settle(check, self._claims(used) + claims)

    # ---- Part 6: paths ----

    def _level(self, index, forward, q):
        """Whether an element carries current in this direction under a query: 'yes', 'maybe' or None."""
        element, keys = self.elements[index], self._keys[index]
        if any(k in q.avoid for k in keys) or (q.only is not None and not any(k in q.only for k in keys)):
            return None
        if element.kind in ('R', 'MATE'):
            return 'yes'
        if element.kind == 'C':
            return 'yes' if q.ac else None
        if element.kind == 'D':
            return 'yes' if q.breakdown or (forward and 'bidirectional' not in element.tags) else None
        return {'on': 'yes', 'off': None}.get(next((q.states[k] for k in keys if k in q.states), None), 'maybe')

    def _out(self, node, q, levels, reverse=False):
        """(step, other node, element index) per element that carries current out of a node (reverse: into it)."""
        for index, other, from_a in self._at[node]:
            forward = from_a != reverse
            level = self._level(index, forward, q)
            if level in levels:
                e = self.elements[index]
                pads = e.pads if forward else e.pads[::-1]
                broken = e.kind == 'D' and not (forward and 'bidirectional' not in e.tags)
                yield (
                    dict(
                        ref=e.ref,
                        element=e.kind,
                        pad_in=pads[0],
                        pad_out=pads[1],
                        node_out=e.b if forward else e.a,
                        tags=[*e.tags, *(['breakdown'] if broken else [])],
                        maybe=level == 'maybe',
                        **({'ohms': e.value.get('ohms')} if e.kind == 'R' else {}),
                    ),
                    other,
                    index,
                )

    def _reach(self, start, q, levels=_ANY, reverse=False):
        seen, queue, passable = {start}, deque([start]), self._passable(start, q=q)
        while queue:
            node = queue.popleft()
            if node in self.rails and node not in passable:
                continue
            for _, other, _ in self._out(node, q, levels, reverse):
                if other not in seen:
                    seen.add(other)
                    queue.append(other)
        return seen

    def reach(
        self,
        start: str,
        *,
        states: Mapping[str, str] | None = None,
        avoid: Names = (),
        ac: bool = False,
        breakdown: bool = False,
        maybe: bool = True,
        reverse: bool = False,
    ) -> set[str]:
        """The nodes current can reach from `start` (reverse: the nodes it can reach `start` from) without
        passing through a rail. maybe=False: through elements that conduct for certain only."""
        q = _query(states, avoid=avoid, ac=ac, breakdown=breakdown)
        return self._reach(start, q, _ANY if maybe else _SURE, reverse)

    def _path(self, a, b, q, levels, weigh=None):
        """The cheapest path from a to b (to any rail of b's group) as steps, or None: fewest steps, or least
        weigh(element) (None: not usable). Under `through` it contains matching elements in that order."""
        goal, tick, targets = len(q.through), itertools.count(), self.group(b)
        passable = self._passable(a, b, q=q) - targets | {a}
        back, cost, heap, done = {(a, 0): None}, {(a, 0): (0.0, 0)}, [((0.0, 0), 0, (a, 0))], set()
        while heap:
            total, _, state = heapq.heappop(heap)
            if state in done:
                continue
            done.add(state)
            if state[0] in targets and state[1] == goal:
                path = []
                while back[state]:
                    state, step = back[state]
                    path.insert(0, step)
                nodes = [a, *(step['node_out'] for step in path)]
                return path if len(set(nodes)) == len(nodes) else self._simple(a, b, q, levels, weigh)
            node, k = state
            if node in self.rails and node not in passable:
                continue
            for step, other, index in self._out(node, q, levels):
                weight = weigh(self.elements[index]) if weigh else 0.0
                after = (other, k + (k < goal and q.through[k] in self._keys[index]))
                if weight is None or after in done:
                    continue
                price = (total[0] + weight, total[1] + 1)
                if after not in cost or price < cost[after]:
                    cost[after], back[after] = price, (state, step)
                    heapq.heappush(heap, (price, next(tick), after))
        return None

    def _simple(self, a, b, q, levels, weigh):
        """_path over simple paths, by bounded enumeration: for the case that the cheapest walk repeats a node."""
        goal, ends, targets = len(q.through), self._reach(b, q, levels, reverse=True), self.group(b)
        passable = self._passable(a, b, q=q) - targets | {a}
        budget, best = [SEARCH_LIMIT], [None, None]

        def walk(node, k, seen, path, total):
            if node in targets:
                if k == goal and (best[0] is None or (total, len(path)) < best[0]):
                    best[:] = (total, len(path)), path
                return
            if node in self.rails and node not in passable:
                return
            for step, other, index in self._out(node, q, levels):
                weight = weigh(self.elements[index]) if weigh else 0.0
                if weight is None or other in seen or other not in ends:
                    continue
                budget[0] -= 1
                if budget[0] < 0:
                    raise _Bound
                walk(
                    other,
                    k + (k < goal and q.through[k] in self._keys[index]),
                    seen | {other},
                    [*path, step],
                    total + weight,
                )

        walk(a, 0, {a}, [], 0.0)
        return best[1]

    def _missing(self, check, a, b):
        missing = [node for node in (a, b) if node not in self.nodes]
        return dict(check, status='fail', reason=f'{", ".join(missing)}: not a net of the board') if missing else None

    def _relied(self, a, b, q):
        """The pads claims a blocked a -> b rests on. Under `through`: those of the parts named. Otherwise those
        of every fitted part with a pad current can reach from a and a pad it can reach b from, because one
        wrong pad map among them could join the two; such a part without a device model leaves it unverified."""
        if q.through:
            refs = {self._owner.get(name, name) for name in q.through} | {
                self._owner[e.ref]
                for e, keys in zip(self.elements, self._keys)
                if e.ref in self._owner and any(k in q.through for k in keys)
            }
        else:
            passable = self._passable(a, b, q=q)
            near, far = (
                {node for node in side if node not in self.rails or node in passable}
                for side in (self._reach(a, q), self._reach(b, q, reverse=True))
            )
            refs = {
                ref
                for ref, part in self.parts.items()
                if near & set(part['pads'].values())
                and far & set(part['pads'].values())
                and not {ref, getattr(self.devices.get(ref), 'kind', None)} & set(q.avoid)
            }
        return [
            self.claim(ref, 'pads', self._used[ref])
            for ref in sorted(refs)
            if ref in self.parts and self.parts[ref]['populated'] and (ref not in self.devices or self._used[ref])
        ]

    def _conducts(self, check, a, b, q, directed, max_ohm, named):
        early = self._missing(check, a, b)
        if early or a in self.group(b):
            return early or dict(check, status='pass', path=[])
        ways = [(a, b)] if directed else [(a, b), (b, a)]

        def best(levels, weigh=None):
            paths = [path for x, y in ways if (path := self._path(x, y, q, levels, weigh)) is not None]
            return min(paths, key=lambda path: (_total(path), len(path)), default=None)

        def found(path, gaps=()):
            used = ((step['ref'], (step['pad_in'], step['pad_out'])) for step in path)
            return settle(
                dict(check, path=path, **given(ohms=None if max_ohm is None else _total(path))),
                self._claims(used),
                gaps,
            )

        try:
            if max_ohm is None:
                path = best(_SURE)
                if path is not None:
                    return found(path)
            else:
                for unknown in (None, 0.0):  # parts of unknown resistance: not usable, then as 0 ohm
                    path = best(_SURE, _ohms(unknown))
                    if path is not None and _total(path) <= max_ohm:
                        return found(
                            path,
                            [
                                dict(ref=step['ref'], reason=f'{step["ref"]}: resistance is not known', state='ohms')
                                for step in path
                                if step.get('ohms', 0.0) is None
                            ],
                        )
                if path is not None:
                    return dict(
                        check,
                        status='fail',
                        path=path,
                        ohms=_total(path),
                        reason=f'{a} reaches {b} through {_total(path):g} ohm at least, more than {max_ohm:g}',
                    )
            path = best(_ANY)
        except _Bound:
            return settle(check, [], [dict(reason=f'path search between {a} and {b} exceeded its bound')])
        if path is not None:
            maybe = ', '.join(dict.fromkeys(step['ref'] for step in path if step['maybe']))
            return dict(
                check,
                status='fail',
                path=path,
                reason=f'{a} reaches {b} only through {maybe}, whose state is not stated',
            )
        gaps = self._unmodelled(named)
        if gaps:
            return settle(check, gaps)
        return dict(check, status='fail', reason=f'{_stated(q)}no path conducts from {a} to {b}')

    def conducts(
        self,
        a: str,
        b: str,
        *,
        states: Mapping[str, str] | None = None,
        through: Names | None = None,
        only: Names | None = None,
        avoid: Names = (),
        directed: bool = True,
        ac: bool = False,
        max_ohm: float | None = None,
    ) -> Check:
        """Pass iff a path of elements that conduct for certain carries current from a to b (directed=False:
        or from b to a; the path then ends at a). through: references or kinds the path contains in this
        order; only: nothing but these; avoid: none of these; max_ohm: bound on the sum of the R elements of
        the path. A switch conducts for certain only in the state `states` gives it: {reference or kind: 'on'
        | 'off'}; unstated, it may conduct, which helps neither conducts nor blocks."""
        q = _query(states, through, only, avoid, ac)
        check = dict(
            what='conducts',
            a=a,
            b=b,
            **given(
                states=states and dict(states),
                through=list(q.through) or None,
                only=q.only and list(q.only),
                avoid=list(q.avoid) or None,
                max_ohm=max_ohm,
            ),
        )
        return self._conducts(check, a, b, q, directed, max_ohm, (*q.through, *(q.only or ())))

    def blocks(
        self,
        a: str,
        b: str,
        *,
        states: Mapping[str, str] | None = None,
        through: Names | None = None,
        avoid: Names = (),
        directed: bool = True,
        ac: bool = False,
        breakdown: bool = False,
        via_rails: bool = False,
    ) -> Check:
        """Pass iff no path of elements that conduct, or may conduct, carries current from a to b (directed=
        False: nor from b to a). through: only paths that contain these count; breakdown: diodes conduct in
        reverse too. A failure gives the shortest such path, with the elements of unstated state marked.
        via_rails: a path may also pass through other supply rails (never a ground): back-feed from one rail to
        another across the rails between them, which a path otherwise never crosses. A net not known as a ground
        (no ground port, no PowerRail reference) is crossed like a supply: more paths, never fewer.
        Unverified where only the body diode of a supply's power stage would join a to b and the supply's model does
        not state whether it conducts (body_diode, kinds.idle_paths): a pass there would rest on nothing."""
        q = _query(states, through, None, avoid, ac, breakdown, via_rails)
        check = dict(
            what='blocks',
            a=a,
            b=b,
            **given(
                states=states and dict(states),
                through=list(q.through) or None,
                avoid=list(q.avoid) or None,
                breakdown=breakdown or None,
                via_rails=via_rails or None,
            ),
        )
        early = self._missing(check, a, b)
        if early or a in self.group(b):
            return early or dict(check, status='fail', path=[], reason=f'{a} and {b} are one node')
        ways = [(a, b)] if directed else [(a, b), (b, a)]
        try:
            for x, y in ways:
                path = self._path(x, y, q, _ANY)
                if path is not None:
                    besides = f' besides {", ".join(q.avoid)}' if q.avoid else ''
                    return dict(
                        check,
                        status='fail',
                        path=path,
                        reason=f'{_stated(q)}{x} conducts to {y}{besides}: {describe(path)}',
                    )
        except _Bound:
            return settle(check, [], [dict(reason=f'path search between {a} and {b} exceeded its bound')])
        return settle(
            check,
            [c for x, y in ways for c in self._relied(x, y, q)],
            [gap for x, y in ways for gap in self._idle_gaps(x, y, q)],
        )

    def _idle_gaps(self, a, b, q):
        """One gap per supply whose body diode, not stated in its model, would complete a path from a to b; [] when
        no such diodes would (and under `through`, where only paths through the named parts count)."""
        targets, passable = self.group(b), self._passable(a, b, q=q) - self.group(b) | {a}
        diodes = [d for d in self._idle if not {d[0], d[1]} & set(q.avoid)] if not q.through else []
        queue, seen = deque([(a, ())]) if diodes else deque(), {a}
        while queue:
            start, used = queue.popleft()
            near = self._reach(start, q)
            if used and near & targets:
                return [
                    dict(ref=ref, state='body_diode', reason=f'{ref}: the body diode of its power stage would carry '
                         f'current from {anode} to {cathode}, and its model does not state whether it does: state '
                         f'body_diode= in {kind}(...) of {ref}, from the datasheet')
                    for ref, kind, anode, cathode in used
                ]  # fmt: skip
            for diode in diodes:
                anode, cathode = diode[2:]
                if anode in near and cathode not in seen and (anode not in self.rails or anode in passable):
                    if cathode in targets or cathode not in self.rails or cathode in passable:
                        seen.add(cathode)
                        queue.append((cathode, (*used, diode)))
        return []

    def cut(
        self,
        a: str,
        b: str,
        refs: Names,
        *,
        states: Mapping[str, str] | None = None,
        directed: bool = True,
        ac: bool = False,
    ) -> Check:
        """Pass iff current gets from a to b and every path it can take runs through the named parts:
        conducts(a, b) and blocks(a, b, avoid=refs), both kept in the check."""
        refs, q = _names(refs), _query(states, ac=ac)
        conducts = self._conducts(
            dict(what='conducts', a=a, b=b, **given(states=states and dict(states))), a, b, q, directed, None, refs
        )
        blocks = self.blocks(a, b, states=states, avoid=refs, directed=directed, ac=ac)
        open_ = [c for c in (conducts, blocks) if c['status'] != 'pass']
        return dict(
            what='cut',
            a=a,
            b=b,
            refs=list(refs),
            status=worst(open_),
            conducts=conducts,
            blocks=blocks,
            **given(
                reason='; '.join(c['reason'] for c in open_) or None,
                unverified=[u for c in open_ for u in c.get('unverified', ())] or None,
            ),
        )

    def resistance(self, a: str, b: str, *, min_ohm: float | None = None, max_ohm: float | None = None) -> Check:
        """The resistance between two nodes of the network of R elements that joins them, reduced exactly
        (series, parallel and bridges). Fail without such a connection or with a value outside min_ohm..max_ohm;
        unverified, without a value, when a part of it has no known resistance."""
        check = dict(what='resistance', a=a, b=b, **given(min_ohm=min_ohm, max_ohm=max_ohm))

        def valued(ohms, claims=(), **more):
            check.update(more, ohms=ohms)
            if (min_ohm is not None and ohms < min_ohm) or (max_ohm is not None and ohms > max_ohm):
                bound = f'less than {min_ohm:g}' if min_ohm is not None and ohms < min_ohm else f'more than {max_ohm:g}'
                through = f' through {", ".join(check["parts"])}' if check['parts'] else ''
                return dict(check, status='fail', reason=f'{a} to {b} is {ohms:g} ohm{through}, {bound}')
            return settle(check, claims)

        early = self._missing(check, a, b)
        if early or a == b:
            return early or valued(0.0, parts=[])
        wires = defaultdict(list)
        for e in self.elements:
            if e.kind == 'R' and e.a != e.b:
                wires[e.a].append(e)
                wires[e.b].append(e)

        def reach(start):
            seen, queue = {start}, [start]
            for node in queue:
                if node not in self.rails or node == start:
                    new = {n for e in wires[node] for n in (e.a, e.b)} - seen
                    seen |= new
                    queue += new
            return seen

        near = reach(a)
        if b not in near:
            return dict(check, status='fail', reason=f'no resistor-only connection between {a} and {b}')
        inner = {node for node in near & reach(b) if node not in self.rails or node in (a, b)}
        edges = list({id(e): e for node in inner for e in wires[node] if e.a in inner and e.b in inner}.values())
        while True:  # branches that end nowhere carry no current
            ends = Counter(node for e in edges for node in (e.a, e.b))
            loose = {node for node, count in ends.items() if count == 1 and node not in (a, b)}
            if not loose:
                break
            edges = [e for e in edges if e.a not in loose and e.b not in loose]
        check['parts'] = sorted({e.ref for e in edges})
        claims = self._claims((e.ref, e.pads) for e in edges)
        gaps = [
            dict(ref=ref, reason=f'{ref}: resistance is not known', state='ohms')
            for ref in sorted({e.ref for e in edges if e.value.get('ohms') is None})
        ]
        if gaps:
            return settle(check, claims, gaps)
        group = {}

        def root(node):
            while node in group:
                node = group[node]
            return node

        for e in edges:
            if not e.value['ohms'] and root(e.a) != root(e.b):
                group[root(e.a)] = root(e.b)
        index = {node: i for i, node in enumerate(sorted({root(n) for e in edges for n in (e.a, e.b)} - {root(b)}))}
        if root(a) == root(b):
            return valued(0.0, claims)
        matrix, current = [[0.0] * len(index) for _ in index], [0.0] * len(index)
        for e in edges:
            i, j = index.get(root(e.a)), index.get(root(e.b))
            for row, other in ((i, j), (j, i)) if i != j else ():
                if row is not None:
                    matrix[row][row] += 1 / e.value['ohms']
                    if other is not None:
                        matrix[row][other] -= 1 / e.value['ohms']
        current[index[root(a)]] = 1.0
        return valued(float(f'{solve_linear(matrix, current)[index[root(a)]]:.12g}'), claims)


# ---- Part 7: checks: their status and their words ----


def worst(checks: Iterable[Check]) -> str:
    """The status of a row: fail outranks unverified outranks pass."""
    return max((c['status'] for c in checks), key=RANK.get, default='pass')


def settle(check: Check, claims: Iterable[Check] = (), gaps: Iterable[Check] = ()) -> Check:
    """A check as the part data it rests on leaves it: unverified by the claims among `claims` that are not
    verified and by further gaps ({ref, reason, ...}), besides those it already holds; a failed check stays
    failed, and one without a status otherwise passes."""
    new = [*{(c['ref'], c['reason']): c for c in claims if c['status'] != 'verified'}.values(), *gaps]
    if check.get('status') == 'fail' or not new:
        return check if 'status' in check else dict(check, status='pass')
    unverified = [*check.get('unverified', ()), *new]
    return dict(
        check,
        status='unverified',
        reason='; '.join(dict.fromkeys(u['reason'] for u in unverified)),
        unverified=unverified,
    )


def describe(path: Iterable[Mapping[str, Any]]) -> str:
    """A path in words: 'Q2 body (pad 3 -> 2, CAP_MID), R5 (pad 1 -> 2, VBUS_B)'."""

    def step(s):
        word = next((' ' + tag for tag in ('body', 'breakdown') if tag in s['tags']), '')
        return (
            f'{s["ref"]}{word} (pad {s["pad_in"]} -> {s["pad_out"]}, {s["node_out"]}'
            f'{"; state not stated" if s["maybe"] else ""})'
        )

    return ', '.join(step(s) for s in path)


def placed(check: Check, ref: bool = True) -> str:
    """A terminal or on_net check in words: 'Q1 drain (pad 3) is on GND, expected SRC_EN'; ref=False leaves
    the reference out."""
    role = _role(check['ref'], check['word'], check['pads'])
    expected = f'{check.get("label") or ""} {check["expected"]}'.strip() if check.get('expected') else 'no connection'
    return f'{role if ref else role[len(check["ref"]) + 1 :]} is {_where(check)}' + (
        f', expected {expected}' if 'expected' in check else ''
    )


def pads_text(pads: Sequence[str]) -> str:
    return ('pad ' if len(pads) == 1 else 'pads ') + ', '.join(pads)


def si(value: float, unit: str) -> str:
    """12e-12, 'F' -> '12 pF'."""
    for scale, prefix in ((1e6, 'M'), (1e3, 'k'), (1, ''), (1e-3, 'm'), (1e-6, 'u'), (1e-9, 'n'), (1e-12, 'p')):
        if abs(value) >= scale * 0.9995:
            return f'{value / scale:.4g} {prefix}{unit}'
    return f'0 {unit}'


def _role(ref, word, pads):
    """'Q1 drain (pad 3)', or 'U1 pad 5' for a pad addressed by its number."""
    return f'{ref} {pads_text(pads)}' if word == 'pad' else f'{ref} {word} ({pads_text(pads)})'


def _where(check):
    return 'on ' + check['net'] if check['net'] else 'not connected'


def _stated(q):
    return 'With ' + ', '.join(f'{ref} {state}' for ref, state in q.states.items()) + ', ' if q.states else ''


class _Query(NamedTuple):
    states: dict
    through: tuple
    only: tuple | None
    avoid: tuple
    ac: bool
    breakdown: bool
    rails: bool = False  # a path may pass through every supply rail (Graph.blocks via_rails)


class _Bound(Exception):
    pass


def _names(value):
    return () if value is None else (value,) if isinstance(value, str) else tuple(value)


def _query(states=None, through=None, only=None, avoid=(), ac=False, breakdown=False, rails=False):
    unknown = sorted(set((states or {}).values()) - set(_STATES))
    if unknown:
        raise ValueError(f'Switch states are on (closed) or off (open), not {unknown}')
    return _Query(
        {ref: _STATES[state] for ref, state in (states or {}).items()},
        _names(through),
        None if only is None else _names(only),
        _names(avoid),
        ac,
        breakdown,
        rails,
    )


def _ohms(unknown):
    """Path weight: the ohms of its R elements; `unknown` for one of unknown resistance (None: not usable)."""

    def weigh(element):
        ohms = element.value.get('ohms') if element.kind == 'R' else 0.0
        return unknown if ohms is None else ohms

    return weigh


def _total(path):
    return sum(step.get('ohms') or 0.0 for step in path)


def solve_linear(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """x of matrix · x = rhs by Gaussian elimination with partial pivoting, in place (both are overwritten)."""
    n = len(rhs)
    for i in range(n):
        pivot = max(range(i, n), key=lambda row: abs(matrix[row][i]))
        matrix[i], matrix[pivot], rhs[i], rhs[pivot] = matrix[pivot], matrix[i], rhs[pivot], rhs[i]
        for row in range(i + 1, n):
            factor = matrix[row][i] / matrix[i][i]
            rhs[row] -= factor * rhs[i]
            for column in range(i, n):
                matrix[row][column] -= factor * matrix[i][column]
    for i in reversed(range(n)):
        rhs[i] = (rhs[i] - sum(matrix[i][c] * rhs[c] for c in range(i + 1, n))) / matrix[i][i]
    return rhs
