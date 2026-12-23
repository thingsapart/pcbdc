# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Systems of several boards, and the control maps traced through them.

A System is board instances under names, joined at mated contacts into one conduction graph: each instance's
netlist plus one MATE element per mated contact pair (mate, cable, joint). Its expectations name two endpoints and
say nothing about the route, so they are independent of every contact map on the way. Rows are
system:<system>:<expectation>:<name>; where a connection fails, diverge names the mate and the contacts at which
the two ends part. Names are those of the joined graph: A/panel/SCK, A/panel/Q1.

    unit = System('unit')
    main = unit.board('main', 'main_board')               # a Board, a board module, a Netlist or a compiled design
    panel = unit.board('panel', 'panel_board')
    unit.cable('ffc', main['J_PANEL'], panel['J_MAIN'], reversed_(10))    # contact n meets contact 11 - n
    unit.expect.connects('sck', main.pin('U1.SCK'), panel.pin('U2.clk'), max_ohm=100)
    unit.expect.isolated('link-lines', panel.net('TX'), panel.net('RX'))
    rows = unit.findings()

A control map says which control is read where: a scan matrix, the shift registers on its sense side and rotary
encoders are traced on the graph of a board or of a system and compared with a map stated separately; export_maps
writes the traced map for firmware. Three facts stay apart here too: the device models say which pad is which
input, phase or switch terminal; the graph says what those pads reach; the declaration states the processor pins
and, per control, where it must be read. Control maps are extensions: scope.scan_matrix(...), scope.encoder(...)
on board.circuit or on a System.

Parts
  1. Contact maps of a mate: straight, reversed_, mapping, facing
  2. Instance and System: board, unit, mate, cable, joint; graph(), findings()
  3. Joining: mated contacts as elements; across, diverge (where a failed connection parts)
  4. End-to-end expectations: connects, pin_map, isolated, pair_polarity, not_fed
  5. The report section `mates`; mutations: reverse_map, move_joint, reorient, on
  6. Control maps: declaring scan_matrix, shift_register, encoder; export_maps
  7. Tracing a scan matrix and an encoder; their rows
  8. The export for firmware (JSON and a C header); the report section `maps`
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Self

from pcbdc.board import DesignError
from pcbdc.circuit.contracts import is_kind, row
from pcbdc.circuit.graph import Element, Graph, Netlist, describe, pads_text, settle, worst
from pcbdc.circuit.spec import EVALUATORS, EXTENSIONS, Expect, Spec, evaluator, extension, report_section
from pcbdc.project import Project, authored_at

if TYPE_CHECKING:
    from pcbdc.board import Board, NetRef, PinRef, Report, RequirementClass
    from pcbdc.circuit.graph import Check

KEY = 'system_expectations'
_DRIVERS = ('push_pull', 'open_drain', 'tristate')


# ---- Part 1: contact maps of a mate ----


class Pin(str):
    """'PATH/REF.ROLE' or 'PATH/REF.PAD' of a board instance."""


class Net(str):
    """'PATH/NET' of a board instance."""


@dataclass(frozen=True)
class Map:
    """Which contact of the first connector meets which of the second. facing: decided when the system is joined."""

    kind: str  # straight | reversed | mapping | facing
    n: int
    pairs: tuple = ()
    flip: bool = False


def straight(n: int) -> Map:
    """Contact k meets contact k, for contacts 1 to n."""
    return Map('straight', n, tuple((str(k), str(k)) for k in range(1, n + 1)))


def reversed_(n: int) -> Map:
    """Contact k meets contact n + 1 - k (a same-side flat cable)."""
    return Map('reversed', n, tuple((str(k), str(n + 1 - k)) for k in range(1, n + 1)))


def mapping(pairs: Mapping[str | int, str | int]) -> Map:
    """{contact of the first connector: contact of the second}, by contact name."""
    pairs = tuple((str(a), str(b)) for a, b in pairs.items())
    if len({b for _, b in pairs}) != len(pairs):
        raise DesignError('mapping: a contact of the second connector is named twice')
    return Map('mapping', len(pairs), pairs)


def facing(n: int, *, flip: bool = False) -> Map:
    """The map the one-dimensional orientation model gives: each connector states the `order` of its n contacts
    along its board's axis; an instance that is rotated by 180 or mirrored (not both) has its axis against the
    system's; contacts at the same place along the axis meet. flip: the cable between them reverses the order."""
    return Map('facing', n, flip=flip)


# ---- Part 2: Instance and System ----


@dataclass
class _Member:
    source: object  # the Netlist of a board instance, or the System of a nested unit
    rotated: int = 0
    mirrored: bool = False
    board: object = None  # the Board the netlist is of, for boards()

    @property
    def turn(self):
        return -1 if (self.rotated == 180) != self.mirrored else 1


@dataclass
class _Mate:
    kind: str  # mate | cable | joint
    a: object  # connector 'PATH/REF'; joint: its pads 'PATH/REF.PAD'
    b: object
    map: Map
    reverse: bool = False  # mutations: reverse_map, move_joint
    moved: tuple = ()


class Instance:
    """A board instance, or a nested unit, of a system by its path. instance['J1'] or part() names a part,
    pin('U1.TX') a role or pad as an endpoint, pad('J1.1') a pad for a joint, net('SCK') a net; unit['panel']
    is an instance inside a unit. All are names of the joined graph, checked against the instance's netlist."""

    def __init__(self, system: System, path: str) -> None:
        self._system, self.path = system, path

    def __getitem__(self, name: str) -> Instance | str:
        path = f'{self.path}/{name}'
        return Instance(self._system, path) if self._system._member(path) else self._system.ref(path)

    part = __getitem__

    def parts(self, *refs: str) -> list[Instance | str]:
        return [self[ref] for ref in refs]

    def pin(self, pin: str) -> Pin:
        return self._system.pin(f'{self.path}/{pin}')

    def pins(self, ref: str, *roles: str) -> list[Pin]:
        return [self.pin(f'{ref}.{role}') for role in roles]

    def pad(self, pad: str) -> str:
        return self._system.pad(f'{self.path}/{pad}')

    def net(self, net: NetRef) -> Net:
        return self._system.net(f'{self.path}/{getattr(net, "name", net)}')


class System:
    """Boards under instance names, nested units, mates between them and what the whole must do.

    members, mates: what was added; intent {evaluator key: [declarations]} and requirements {row id: {cls, text}}:
    what was declared. graph() is the joined conduction graph, findings() the rows. A System is also a scope for
    spec.extension methods (system.NAME(...), as board.circuit.NAME): it offers ref, pin, net, rail and
    declare, and evaluates what they declare with the registered evaluator on the joined graph. Only its own
    declarations are evaluated; those of a nested unit are that unit's rows."""

    def __init__(self, name: str) -> None:
        self.name, self.members, self.mates, self.intent, self.requirements, self.rails = name, {}, {}, {}, {}, {}
        self.in_option = None  # the build option (options.py) a configured copy is in

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith('_') or name not in EXTENSIONS:
            raise AttributeError(f'A system has no method {name}')
        return lambda *args, **kwargs: EXTENSIONS[name](self, *args, **kwargs)

    # Building.

    def _add(self, name, member):
        if not name or '/' in name or name in self.members or member.rotated not in (0, 180):
            raise DesignError(
                f'{self.name}: instance {name} needs a new name without / and rotated=0 or 180 '
                '(the orientation model is one-dimensional)'
            )
        self.members[name] = member
        return Instance(self, name)

    def board(
        self,
        name: str,
        source: Board | ModuleType | str | Path | Netlist | Report,
        *,
        variant: str | None = None,
        dnp: Collection[str] = (),
        rotated: int = 0,
        mirrored: bool = False,
        design: Report | str | Path | None = None,
        build_args: Mapping[str, Any] | None = None,
        option: str | None = None,
    ) -> Instance:
        """A board instance. source: a Board, a board module of the active project (its name, or the module:
        build(**build_args)), a Netlist, or a compiled design (the dict, its design.json or bundle directory).
        variant, dnp: what this instance fits; option: the build option of the board it is configured in.
        design: a compiled or routed design of the Board whose wiring is taken instead of the source's
        (Netlist.with_wiring). rotated (0 or 180), mirrored: its orientation in the system, for facing maps.
        Returns its Instance."""
        board = None
        if isinstance(source, Netlist):
            if variant is not None or dnp or design is not None:
                raise DesignError(f'{self.name}: {name} is given as a netlist, which has its variant, DNP and wiring')
            netlist = source.copy()
        elif isinstance(source, dict) or (
            isinstance(source, (str, Path)) and (Path(source).is_dir() or str(source).endswith('.json'))
        ):
            netlist = Netlist.from_design(source, variant=variant, dnp=dnp)
        else:
            module = Project.open().module(source) if isinstance(source, str) else source
            board = module.build(**(build_args or {})) if hasattr(module, 'build') else module
            netlist = board.circuit.netlist(variant=variant, dnp=dnp, design=design)
        if option is not None:
            from pcbdc.circuit.options import configure

            if option not in netlist.options:
                raise DesignError(f'{self.name}: {name} has no build option {option}')
            netlist = configure(netlist, netlist.options[option])
        return self._add(name, _Member(netlist, rotated, mirrored, board))

    def unit(self, name: str, system: System, *, rotated: int = 0, mirrored: bool = False) -> Instance:
        """A nested system under a name, as a copy: what is added to `system` later is not part of it. Its
        orientation turns every instance in it. Returns its Instance: unit['panel'] is a board inside."""
        return self._add(name, _Member(system.copy(), rotated, mirrored))

    def _mate(self, name, mate):
        if not name or '/' in name or name in self.mates:
            raise DesignError(f'{self.name}: mate {name} needs a new name without /')
        self.mates[name] = mate

    def mate(self, name: str, a: str, b: str, map: Map) -> None:
        """Two connectors (device kind connector) plugged into each other; map: straight, reversed_, mapping or
        facing. A stated map is compared with what the orientation model says faces what."""
        self._mate(name, _Mate('mate', self.ref(a), self.ref(b), map))

    def cable(self, name: str, a: str, b: str, map: Map) -> None:
        """Two connectors joined by a cable; map as for mate. The cable decides the map, so a stated one is not
        compared with the orientation of the boards (facing(n, flip=) derives it from them)."""
        self._mate(name, _Mate('cable', self.ref(a), self.ref(b), map))

    def joint(
        self,
        name: str,
        pads: Mapping[str, str] | Sequence[str],
        to: Sequence[str] | None = None,
        *,
        stated: Mapping[str, str] | None = None,
    ) -> None:
        """Pads soldered or pressed onto each other. pads: {pad: pad}; or, with `to`, the pads of each side in
        the order they lie along its board's axis, paired by the orientation model (facing). stated: with `to`,
        the pairs {pad: pad} meant; they are made and compared with the model, as a mate's stated map is, so a
        wrong orientation of an instance fails the joint's row."""
        a, b = (list(pads), list(pads.values())) if to is None else (list(pads), list(to))
        a, b, pairs = (
            [self.pad(p) for p in a],
            [self.pad(p) for p in b],
            tuple((self.pad(x), self.pad(y)) for x, y in (stated or {}).items()),
        )
        if (
            not a
            or len(a) != len(b)
            or len(set(a)) != len(a)
            or len(set(b)) != len(b)
            or stated is not None
            and (
                to is None or len(pairs) != len(a) or {x for x, _ in pairs} != set(a) or {y for _, y in pairs} != set(b)
            )
        ):
            raise DesignError(
                f'{self.name}: joint {name} needs as many pads on each side, each once, and stated pairs '
                'only beside `to`, each pad of both sides once'
            )
        self._mate(
            name, _Mate('joint', a, b, Map('facing' if to is not None and not pairs else 'mapping', len(a), pairs))
        )

    def copy(self) -> Self:
        """An independent copy (netlists, nested units, mates, declarations); the Boards are shared."""
        new = copy.copy(self)
        new.members = {name: replace(m, source=m.source.copy()) for name, m in self.members.items()}
        new.mates = {name: replace(m) for name, m in self.mates.items()}
        new.intent, new.requirements, new.rails = (
            copy.deepcopy(self.intent),
            copy.deepcopy(self.requirements),
            dict(self.rails),
        )
        return new

    def boards(self) -> list[Board]:
        """The Boards the instances were built from, each once: report them beside the system."""
        found = {}
        for member in self.members.values():
            for board in member.source.boards() if isinstance(member.source, System) else [member.board]:
                if board is not None:
                    found[id(board)] = board
        return list(found.values())

    # Names: the scope of expectations and of extensions.

    def _member(self, path):
        system, member = self, None
        for name in path.split('/'):
            member = system.members.get(name) if system is not None else None
            if member is None:
                return None
            system = member.source if isinstance(member.source, System) else None
        return member

    def _local(self, name, what):
        """(netlist, name on its board) of 'PATH/NAME'."""
        path, _, rest = str(name).rpartition('/')
        member = self._member(path) if path else None
        if member is None or isinstance(member.source, System):
            raise DesignError(f'{self.name}: {what} {name} names no board instance (INSTANCE/NAME)')
        return member.source, rest

    def ref(self, name: str) -> str:
        """A part 'PATH/REF' (or one member of an array, 'PATH/REF.MEMBER')."""
        netlist, ref = self._local(name, 'part')
        if ref not in netlist.parts and ref.rpartition('.')[0] not in netlist.parts:
            raise DesignError(f'{self.name}: {name} is not a part of {netlist.board}')
        return str(name)

    def pad(self, name: str) -> str:
        """A pad 'PATH/REF.PAD', by its number."""
        netlist, pad = self._local(name, 'pad')
        ref, _, number = pad.rpartition('.')
        if number not in netlist.parts.get(ref, {}).get('pads', {}):
            raise DesignError(f'{self.name}: {name} is not a pad of {netlist.board}')
        return str(name)

    def pin(self, name: str) -> Pin:
        """A role or pad 'PATH/REF.ROLE' of a part: an endpoint."""
        netlist, pin = self._local(name, 'pin')
        ref, _, role = pin.rpartition('.')
        device = netlist.devices.get(ref)
        if ref not in netlist.parts or (
            role not in netlist.parts[ref]['pads'] and device is not None and role not in device.roles
        ):
            raise DesignError(f'{self.name}: {name} is not a role or pad of a part of {netlist.board}')
        return Pin(name)

    def net(self, name: str) -> Net:
        """A net 'PATH/NET' of a board instance: an endpoint."""
        netlist, net = self._local(name, 'net')
        if net not in netlist.rails and not any(net in part['pads'].values() for part in netlist.parts.values()):
            raise DesignError(f'{self.name}: {name} is not a net of {netlist.board}')
        return Net(name)

    def end(self, name: str) -> Net | Pin:
        """An endpoint: a Net as it is, anything else as a pin."""
        return self.net(name) if isinstance(name, Net) else self.pin(name)

    def rail(self, net: str, kind: str) -> None:
        """A net of the joined graph that a declaration names as supply or ground."""
        self.rails[net] = 'ground' if 'ground' in (kind, self.rails.get(net)) else 'supply'

    def declare(self, key: str, id: str, cls: RequirementClass, text: str, **item: Any) -> str:
        """Store {id, **item} under intent[key] for the registered evaluator of that key. An id circuit:REST,
        as a board's declarations have, becomes system:<system>:REST."""
        id = f'system:{self.name}:{id[len("circuit:") :]}' if id.startswith('circuit:') else id
        if id in self.requirements or key not in EVALUATORS:
            raise DesignError(f'{self.name}: {id} is declared twice, or {key} has no evaluator')
        self.requirements[id] = dict(cls=cls, text=text)
        self.intent.setdefault(key, []).append(dict(id=id, **item))
        return id

    contract, _value, _one = Spec.contract, Spec._value, Spec._one  # a registered contract, in the names above

    @property
    def expect(self) -> _Expect:
        return _Expect(self)

    # Evaluation.

    def _flat(self, prefix='', turn=1):
        """({instance path: (netlist, +1 or -1: its axis along the system's)}, [(mate path, _Mate, prefix)])."""
        instances, mates = {}, [(prefix + name, mate, prefix) for name, mate in self.mates.items()]
        for name, member in self.members.items():
            if isinstance(member.source, System):
                inner, more = member.source._flat(f'{prefix}{name}/', turn * member.turn)
                instances.update(inner)
                mates += more
            else:
                instances[prefix + name] = (member.source, turn * member.turn)
        return instances, mates

    def _join(self):
        instances, mates = self._flat()
        graph = Graph()
        for path, (netlist, _) in instances.items():
            graph.add(netlist, path)
        graph.rails.update(self.rails)
        turns = {path: turn for path, (_, turn) in instances.items()}
        return graph, {name: _mated(graph, name, mate, prefix, turns) for name, mate, prefix in mates}

    def graph(self) -> Graph:
        """The joined conduction graph: every instance under its path (Graph.add) and one MATE element per mated
        contact pair, whose ref is the mate's path and whose value is {kind, a, b}: the two ends as {ref, contact,
        word (contact | pad), pads, node}. What modes and further evaluators work on."""
        return self._join()[0]

    def findings(self) -> list[Report]:
        """The rows: one per mate (its contacts exist; a stated map of a mate agrees with the orientation of the
        boards), then those of every declaration, each with its cls and text. A system with build options
        (system.option) is evaluated in each, as a board is (options.across)."""
        from pcbdc.circuit import options

        declared = {item['name']: item for item in self.intent.get(options.KEY, ()) if 'name' in item}
        if self.in_option is None and declared:
            names = [options.DEFAULT, *(name for name in declared if name != options.DEFAULT)]
            return options.combine(
                [
                    (
                        name,
                        declared.get(name),
                        options.configure_system(self, declared.get(name) or options.declaration(name)).findings(),
                    )
                    for name in names
                ]
            )
        graph, mates = self._join()
        rows = [
            dict(
                row(graph, f'system:{self.name}:mate:{name}', checks, system=self.name, expectation='mate', name=name),
                cls='hard',
                text=f'{name}: the mated contacts exist and face each other',
            )
            for name, checks in mates.items()
        ]
        return rows + [
            dict(found, **self.requirements.get(found['id'], dict(cls='hard', text='')))
            for key, items in self.intent.items()
            for found in EVALUATORS[key](graph, [i for i in items if options.scoped(i, self.in_option)])
        ]


# ---- Part 3: joining: mated contacts as elements of the graph ----


def _end_text(graph, end):
    """'A/main/J_PANEL contact 8 (A/main/MISO)'."""
    return f'{end["ref"]} {end["word"]} {end["contact"]} ({"not connected" if end["node"] in graph.private else end["node"]})'


def _mated(graph, name, mate, prefix, turns):
    """Insert the MATE elements of one mate; return the checks of its row."""
    joint = mate.kind == 'joint'
    if joint:
        a, b = ([tuple((prefix + pad).rpartition('.')[::2]) for pad in side] for side in (mate.a, mate.b))
        checks = []
    else:
        refs = [prefix + mate.a, prefix + mate.b]
        checks = [is_kind(graph, ref, 'connector') for ref in refs]
        a, b = (
            [(ref, contact) for contact in (graph.devices[ref].props['order'] if c['status'] == 'pass' else ())]
            for ref, c in zip(refs, checks)
        )
    check = dict(what='mate', mate=name, kind=mate.kind, map=mate.map.kind, **({} if joint else dict(refs=refs)))
    said, faced = [], None
    if a and b and len(a) == len(b) == mate.map.n:
        same = turns[a[0][0].rpartition('/')[0]] == turns[b[0][0].rpartition('/')[0]]
        faced = list(zip(a, b[::-1] if same == mate.map.flip else b))
    if mate.map.kind == 'facing':
        pairs = faced or []
        if faced is None and all(c['status'] == 'pass' for c in checks):
            said.append(
                f'facing({mate.map.n}) of {name} needs {mate.map.n} contacts in order on each side, found {len(a)} and {len(b)}'
            )
    elif joint:
        pairs = [tuple(tuple((prefix + pad).rpartition('.')[::2]) for pad in pair) for pair in mate.map.pairs] or list(
            zip(a, b)
        )
    else:
        pairs = [((refs[0], x), (refs[1], y)) for x, y in mate.map.pairs]
    if mate.reverse:
        pairs = list(zip([x for x, _ in pairs], [y for _, y in pairs][::-1]))
    for moved in mate.moved:
        found = [
            i
            for key in moved
            for i, ((ref, contact), _) in enumerate(pairs)
            if key in (contact, f'{ref}.{contact}'[len(prefix) :])
        ]
        if len(found) != 2:
            raise DesignError(f'{name}: {" and ".join(moved)} are not two of its contacts')
        (i, j), others = found, [y for _, y in pairs]
        others[i], others[j] = others[j], others[i]
        pairs = list(zip([x for x, _ in pairs], others))
    if (mate.kind == 'mate' or joint and mate.map.pairs) and mate.map.kind != 'facing' and faced is not None:
        expected = dict(faced)
        wrong = [(x, y) for x, y in pairs if expected.get(x) != y]
        if wrong:
            (x, y), boards = wrong[0], ' and '.join(side[0][0].rpartition('/')[0] for side in (a, b))
            face = expected.get(x, (None, 'none'))
            said.append(
                (
                    f'The stated map of {name} lets {x[0]}.{x[1]} meet {y[0]}.{y[1]}; by the order of its pads and the orientation '
                    f'of {boards} it faces {face[0]}.{face[1]}'
                    if joint
                    else f'The stated map of {name} lets {x[0]} contact {x[1]} meet contact {y[1]} of {y[0]}; by the contact order of '
                    f'the connectors and the orientation of {boards} it faces contact {face[1]}'
                )
                + (f' ({len(wrong)} {"pads" if joint else "contacts"} differ)' if len(wrong) > 1 else '')
            )
    claims, joined = [], []
    for sides in pairs:
        ends = []
        for ref, contact in sides:
            found = graph.terminal(ref, contact)
            if 'node' not in found or found['status'] == 'fail':
                said.append(found.get('reason') or f'{ref} has no contact {contact}')
                continue
            word = 'pad' if joint or found['word'] == 'pad' else 'contact'
            claims += [graph.claim(ref, 'pads', found['pads'])] if word == 'contact' else []
            ends.append(dict(ref=ref, contact=contact, word=word, pads=found['pads'], node=found['node']))
        if len(ends) == 2:
            graph.insert(
                Element(
                    name,
                    'MATE',
                    ends[0]['node'],
                    ends[1]['node'],
                    (ends[0]['pads'][0], ends[1]['pads'][0]),
                    dict(kind=mate.kind, a=ends[0], b=ends[1]),
                    (),
                    None,
                ),
                name.rpartition('/')[2],
            )
            joined.append([f'{end["ref"]}.{end["contact"]}' for end in ends])
    check = dict(
        check,
        pairs=joined,
        status='fail' if said else 'pass',
        **({'reason': '. '.join(dict.fromkeys(said))} if said else {}),
    )
    return [*checks, settle(check, claims)]


def across(graph: Graph, check: Check) -> Check:
    """A conducts check with the mated contacts its path crosses under `mates`: it then rests on the pad maps of
    those connectors as well."""
    crossed = []
    for step in check.get('path') or ():
        if step['element'] == 'MATE':
            e = next(
                e
                for e in graph.elements
                if e.kind == 'MATE'
                and e.ref == step['ref']
                and step['node_out'] in (e.a, e.b)
                and {step['pad_in'], step['pad_out']} == set(e.pads)
            )
            crossed.append(dict(mate=e.ref, a=e.value['a'], b=e.value['b']))
    claims = [
        graph.claim(end['ref'], 'pads', end['pads'])
        for m in crossed
        for end in (m['a'], m['b'])
        if end['word'] == 'contact'
    ]
    return settle(dict(check, mates=crossed) if crossed else check, claims)


def diverge(graph: Graph, a: str, b: str, target: str | None = None) -> Report:
    """Where two nodes that nothing joins part. Every mate that the two sides arrive at from its two ends, on
    different contacts, is a place where an exchange explains it; nearest to `a` first: {mate, kind, arrives, meets (the contacts a's
    side takes), expected, expected_from (those b is reached from)}, each {ref, contact, word, pads, node}.
    Connectivity alone cannot tell several such mates apart. Without one: how far each side is carried.
    Returns {reason, parts}; target: what b is called in the reason."""
    target = target or b

    def arrivals(start):
        """{mate: (steps from start, side reached first, element)} of the nearest contact pair of each mate."""
        seen = graph.reach(start, maybe=False) | graph.reach(start, maybe=False, reverse=True)
        seen, found = {n for n in seen if n not in graph.rails or n in graph.group(start)}, {}
        for e in graph.elements:
            if e.kind == 'MATE' and (e.a in seen or e.b in seen):
                first = min(
                    (len(graph.conducts(start, node, directed=False).get('path', ())), side)
                    for side, node in (('a', e.a), ('b', e.b))
                    if node in seen
                )
                if e.ref not in found or first < found[e.ref][:2]:
                    found[e.ref] = (*first, e)
        return found

    other = dict(a='b', b='a')
    near, far = arrivals(a), arrivals(b)
    parts = []
    for name in sorted((m for m in near if m in far and near[m][1] != far[m][1]), key=lambda m: near[m][0]):
        (_, side, met), wanted = near[name], far[name][2]
        parts.append(
            dict(
                mate=name,
                kind=met.value['kind'],
                arrives=met.value[side],
                meets=met.value[other[side]],
                expected=wanted.value[other[side]],
                expected_from=wanted.value[side],
            )
        )
    text = lambda end: _end_text(graph, end)
    if len(parts) == 1:
        p = parts[0]
        return dict(
            parts=parts,
            reason=f'{text(p["arrives"])} meets {text(p["meets"])} through {p["mate"]}; {target} is reached from '
            f'{text(p["expected"])}, which meets {text(p["expected_from"])}',
        )
    if parts:
        return dict(
            parts=parts,
            reason=f'the two sides arrive on different contacts at {len(parts)} mates, and an exchange at any one of '
            f'them explains it; nearest to {a} first: '
            + '; '.join(
                f'{p["mate"]}: {text(p["arrives"])} meets {text(p["meets"])}, {target} is reached from {text(p["expected"])}'
                for p in parts
            ),
        )
    ends = [max(found.values(), key=lambda f: f[0], default=None) for found in (near, far)]
    reached = [f and f[2].value[other[f[1]]] for f in ends]
    said = (
        (f'it is carried as far as {text(reached[0])}' if reached[0] else 'it reaches no mated contact')
        + '; '
        + (
            f'{target} is reached from {text(reached[1])}'
            if reached[1]
            else f'{target} is reached from no mated contact'
        )
    )
    boards = {end['ref'].rpartition('/')[0] for end in reached if end}
    if all(reached) and len(boards) == 1:
        said += f'; nothing joins the two on {boards.pop()}'
    return dict(reason=said, parts=[])


# ---- Part 4: end-to-end expectations ----
# Each is (graph, **params) -> checks. Endpoints are nets of the joined graph or pins REF.ROLE.


def _endpoint(graph, end):
    """(node, what to call it, its terminal check or None) of an endpoint."""
    if isinstance(end, Net) or (not isinstance(end, Pin) and end in graph.nodes):
        return (
            (end, end, None)
            if end in graph.nodes
            else (None, end, dict(what='net', net=end, status='fail', reason=f'{end} is not a net of the system'))
        )
    check = graph.pin(end)
    if 'node' not in check or check['status'] == 'fail':
        return None, end, check
    pads, contact = (
        pads_text(check['pads']),
        'contact ' if getattr(graph.device(check['ref'])[1], 'kind', None) == 'connector' else '',
    )
    return (
        check['node'],
        f'{check["ref"]} {pads}' if check['word'] == 'pad' else f'{check["ref"]} {contact}{check["word"]} ({pads})',
        check,
    )


def _joined(graph, a, b, max_ohm=None, through=()):
    """The checks of one connection: the endpoints, then a path either way across mates, links and resistors;
    where there is none, where the two sides part (diverge)."""
    (na, la, ca), (nb, lb, cb) = _endpoint(graph, a), _endpoint(graph, b)
    ends = [c for c in (ca, cb) if c is not None]
    if na is None or nb is None:
        return ends
    check = across(graph, graph.conducts(na, nb, directed=False, max_ohm=max_ohm, through=list(through) or None))
    if check['status'] == 'fail' and 'path' not in check:
        found = diverge(graph, na, nb, lb)
        check = dict(check, reason=f'{la} does not reach {lb}: {found["reason"]}', diverge=found['parts'])
    return [*ends, check]


def _pin_map(graph, pairs):
    return [check for a, b in pairs for check in _joined(graph, a, b)]


def _isolated(graph, a, b):
    (na, _, ca), (nb, _, cb) = _endpoint(graph, a), _endpoint(graph, b)
    ends = [c for c in (ca, cb) if c is not None]
    return ends if na is None or nb is None else [*ends, graph.blocks(na, nb, directed=False)]


def _pair_polarity(graph, a, b):
    checks = [check for x, y in zip(a, b) for check in _joined(graph, x, y)]
    crossed = [_joined(graph, x, y)[-1] for x, y in zip(a, b[::-1])]
    if any(c['status'] == 'fail' for c in checks) and all(c['status'] != 'fail' for c in crossed):
        checks.insert(
            0,
            dict(
                what='polarity',
                status='fail',
                reason=f'P and N arrive exchanged: {a[0]} reaches {b[1]} and {a[1]} reaches {b[0]}',
            ),
        )
    return checks


def _not_fed(graph, pins):
    return [check for pin in pins for check in _unfed(graph, pin)]


def _unfed(graph, pin):
    """No supply rail and no driver port of another part has a certain or possible DC path to the pin."""
    node, label, end = _endpoint(graph, Pin(pin))
    if node is None:
        return [end]
    own, check = graph.device(pin.rpartition('.')[0])[0], dict(what='not_fed', pin=pin, node=node)
    back = graph.reach(node, reverse=True)
    feeds = sorted(n for n in back if graph.rails.get(n) == 'supply') + [
        e.a
        for e in graph.elements
        if e.kind == 'PORT' and e.a in back and e.value.get('character') in _DRIVERS and graph.device(e.ref)[0] != own
    ]
    if node in feeds:
        return [
            end,
            dict(check, status='fail', feeds=feeds, reason=f'{label} is on {node}, which is a supply rail or driven'),
        ]
    if feeds:
        path = graph.blocks(feeds[0], node).get('path', [])
        return [
            end,
            dict(
                check, status='fail', feeds=feeds, path=path, reason=f'{label} is fed from {feeds[0]}: {describe(path)}'
            ),
        ]
    inner = {n for n in back if n not in graph.rails or n in graph.group(node)}
    conducting = {graph.device(e.ref)[0] for e in graph.elements if e.kind not in ('PORT', 'MATE')}
    touching = [
        ref
        for ref, part in graph.parts.items()
        if ref != own and part['populated'] and not graph.inert(ref) and inner & set(part['pads'].values())
    ]
    claims = [graph.claim(ref) for ref in touching if ref not in graph.devices or ref in conducting]
    claims += [
        graph.claim(side['ref'], 'pads', side['pads'])
        for e in graph.elements
        if e.kind == 'MATE' and {e.a, e.b} & inner
        for side in (e.value['a'], e.value['b'])
        if side['word'] == 'contact'
    ]
    return [end, settle(dict(check, status='pass'), claims)]


_CHECKS = dict(connects=_joined, pin_map=_pin_map, isolated=_isolated, pair_polarity=_pair_polarity, not_fed=_not_fed)


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per end-to-end expectation {id, system, expectation, name, params, source} on a joined graph."""
    return [
        row(
            graph,
            item['id'],
            _CHECKS[item['expectation']](graph, **item['params']),
            system=item['system'],
            expectation=item['expectation'],
            name=item['name'],
            source=item['source'],
            expected=item['params'],
        )
        for item in items
    ]


class _Expect(Expect):
    """system.expect: end-to-end expectations, each under a name of its own: system:<system>:<expectation>:<name>.
    Endpoints are pins or nets of instances; no expectation names a mate or a contact, so each is independent of
    every contact map on the way. Registered contracts are declared as on a board (Expect), in system names."""

    def _declare(self, expectation, name, text, cls, reason, **params):
        system = self._scope
        return system.declare(
            KEY,
            f'system:{system.name}:{expectation.replace("_", "-")}:{name}',
            cls,
            f'{name}: {text}' + (f': {reason}' if reason else ''),
            system=system.name,
            expectation=expectation,
            name=name,
            params=params,
            source=authored_at(),
        )

    def connects(
        self,
        name: str,
        a: str,
        b: str,
        *,
        max_ohm: float | None = None,
        through: str | Iterable[str] = (),
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """a and b conduct to each other across mates, links and resistors, within max_ohm; through: series parts
        the path contains, in order. A failure names the mate and contacts at which the two sides part."""
        s = self._scope
        return self._declare(
            'connects',
            name,
            f'{a} connects to {b}',
            cls,
            reason,
            a=s.end(a),
            b=s.end(b),
            max_ohm=max_ohm,
            through=[s.ref(part) for part in ([through] if isinstance(through, str) else through)],
        )

    def pin_map(self, name: str, pairs: Mapping[str, str], *, cls: RequirementClass = 'hard', reason: str = '') -> str:
        """{endpoint: endpoint}: each pair connects, as in connects."""
        s = self._scope
        return self._declare(
            'pin_map',
            name,
            f'{len(pairs)} connections',
            cls,
            reason,
            pairs=[[s.end(a), s.end(b)] for a, b in pairs.items()],
        )

    def isolated(self, name: str, a: str, b: str, *, cls: RequirementClass = 'hard', reason: str = '') -> str:
        """No certain or possible DC path between a and b, either way."""
        return self._declare(
            'isolated', name, f'{a} is isolated from {b}', cls, reason, a=self._scope.end(a), b=self._scope.end(b)
        )

    def pair_polarity(
        self, name: str, a: Sequence[str], b: Sequence[str], *, cls: RequirementClass = 'hard', reason: str = ''
    ) -> str:
        """a, b: (P, N) at each end of a differential pair: P arrives on P and N on N across every mate."""
        s = self._scope
        return self._declare(
            'pair_polarity',
            name,
            'P meets P and N meets N',
            cls,
            reason,
            a=[s.end(x) for x in a],
            b=[s.end(x) for x in b],
        )

    def not_fed(self, name: str, *pins: str, cls: RequirementClass = 'hard', reason: str = '') -> str:
        """No certain or possible DC path from a supply rail or from a driver port of another part, anywhere in the
        system, to the named pins: a part that is fitted and deliberately left unpowered."""
        return self._declare(
            'not_fed', name, f'{", ".join(pins)} not fed', cls, reason, pins=[self._scope.pin(pin) for pin in pins]
        )


# ---- Part 5: the report section `mates`, and mutations ----
# A mutation gives a changed copy of a system. A name is a path (A/ffc) or its end (ffc: in every unit).


@report_section('mates')
def _mates(subject, rows):
    """Every mated contact pair of a system: the wiring fact the rows rest on besides the boards' netlists."""
    if not isinstance(subject, System):
        return None
    graph = subject.graph()
    return [
        dict(mate=e.ref, kind=e.value['kind'], a=_end_text(graph, e.value['a']), b=_end_text(graph, e.value['b']))
        for e in graph.elements
        if e.kind == 'MATE'
    ]


def _mutation(table, name, change):
    def apply(system, prefix=''):
        hits = 0
        for key, item in getattr(system, table).items():
            if f'/{prefix}{key}'.endswith(f'/{name}'):
                getattr(system, table)[key], hits = change(item), hits + 1
        return hits + sum(
            apply(m.source, f'{prefix}{key}/') for key, m in system.members.items() if isinstance(m.source, System)
        )

    def mutate(system):
        changed = system.copy()
        if not apply(changed):
            raise DesignError(f'{system.name}: nothing is named {name}')
        return changed

    return mutate


def reverse_map(mate: str) -> Callable[[System], System]:
    """The contacts of the second side in reverse order: a cable or mate turned over."""
    return _mutation('mates', mate, lambda m: replace(m, reverse=not m.reverse))


def move_joint(mate: str, a: str, b: str) -> Callable[[System], System]:
    """Exchange what two contacts of the first side meet; a, b: contact names, or pads PATH/REF.PAD of a joint."""
    return _mutation('mates', mate, lambda m: replace(m, moved=(*m.moved, (str(a), str(b)))))


def reorient(instance: str, *, rotated: int | None = None, mirrored: bool | None = None) -> Callable[[System], System]:
    """Another orientation of one instance or unit."""
    return _mutation(
        'members',
        instance,
        lambda m: replace(
            m, rotated=m.rotated if rotated is None else rotated, mirrored=m.mirrored if mirrored is None else mirrored
        ),
    )


def on(instance: str, mutation: Callable[[Netlist], Netlist]) -> Callable[[System], System]:
    """A netlist mutation (pcbdc.circuit.testing: rewire, swap_pads, remove, ...) on one board instance."""
    return _mutation('members', instance, lambda m: replace(m, source=mutation(m.source)))


# ---- Part 6: control maps: which control is read where ----

MAPS_KEY = 'circuit_control_maps'
SCHEMA = 'pcbdc-control-map/1'
_DIODES = (None, 'drive-to-switch', 'switch-to-drive')
_PHASES = dict(a=('a',), b=('b',), push=('s1', 's2'))
_WORDS = dict(a='A', b='B', push='push')


@extension('shift_register')
def shift_register(spec: Spec | System, *parts: str, out: PinRef) -> Report:
    """The sense side of a scan matrix read through parallel-in shift registers (device kind shift_register):
    the parts of the chain in any order and the processor pin `out` that reads it. Which register is read first
    comes from the wiring, the bit order within each from its device model."""
    return dict(kind='shift_register', parts=[spec.ref(part) for part in parts], out=spec.pin(out))


@extension('scan_matrix')
def scan_matrix(
    spec: Spec | System,
    name: str,
    *,
    switches: Iterable[str],
    drive: Iterable[PinRef],
    sense: Iterable[PinRef] | Report,
    expect: Mapping[str, Sequence[int]] | None = None,
    diode: str | None = None,
    axes: Iterable[str] = ('row', 'column'),
    cls: RequirementClass = 'hard',
    reason: str = '',
) -> str:
    """A scan matrix: `switches` (device kind switch), each closing one path from a drive line to a sense line.
    drive: the processor pins that drive, in index order; sense: the pins that read, in index order, or
    scope.shift_register(...). expect: the stated map {control: (drive index, sense index or bit read)}, a control
    being the reference of its switch without the instance path. diode: 'drive-to-switch' or 'switch-to-drive'
    when every switch has a diode in that direction, which is then checked. axes: what drive and sense lines are
    called. Row circuit:scan-map:<name> (system:<system>:scan-map:<name>)."""
    switches = [spec.ref(switch) for switch in switches]
    controls = [_control(switch) for switch in switches]
    stated = None if expect is None else {str(control): [int(i) for i in where] for control, where in expect.items()}
    if diode not in _DIODES or len(set(controls)) != len(controls) or set(stated or ()) - set(controls):
        raise DesignError(
            f'scan_matrix {name}: diode is one of {_DIODES[1:]}, switches differ in their reference '
            'and the stated map names switches of the matrix'
        )
    sense = sense if isinstance(sense, dict) else dict(kind='pins', pins=[spec.pin(pin) for pin in sense])
    return spec.declare(
        MAPS_KEY,
        f'circuit:scan-map:{name}',
        cls,
        f'{name}: scan matrix read as stated' + (f': {reason}' if reason else ''),
        map='scan_matrix',
        name=name,
        switches=switches,
        drive=[spec.pin(pin) for pin in drive],
        sense=sense,
        diode=diode,
        axes=list(axes),
        stated=stated,
    )


@extension('encoder')
def encoder(
    spec: Spec | System,
    name: str,
    part: str,
    *,
    a: PinRef,
    b: PinRef,
    push: PinRef | None = None,
    common: NetRef | None = None,
    cls: RequirementClass = 'hard',
    reason: str = '',
) -> str:
    """A rotary encoder (device kind encoder) and the stated processor pins of its phases A and B and of its push
    switch; common: the net its common contact, and the other side of the push switch, must be on. Row
    circuit:encoder-map:<name>."""
    return spec.declare(
        MAPS_KEY,
        f'circuit:encoder-map:{name}',
        cls,
        f'{name}: encoder read as stated' + (f': {reason}' if reason else ''),
        map='encoder',
        name=name,
        part=spec.ref(part),
        a=spec.pin(a),
        b=spec.pin(b),
        push=None if push is None else spec.pin(push),
        common=None if common is None else spec.net(common),
    )


@extension('export_maps')
def export_maps(spec: Spec | System, directory: str | Path) -> Report:
    """Write the control maps a board (board.circuit.export_maps) or a system declares: export()."""
    if hasattr(spec, 'graph'):
        return export(spec.name, spec.graph(), spec.intent.get(MAPS_KEY, []), directory)
    return export(spec.board.name, Graph(spec.netlist()), spec.board.intent.get(MAPS_KEY, []), directory)


# ---- Part 7: tracing a scan matrix and an encoder ----


def _control(ref):
    return ref.rpartition('/')[2]


def _at(check):
    """A processor pin as the export names it: {pin, pad, net}."""
    return dict(pin=f'{check["ref"]}.{check["role"]}', pad=check['pads'][0], net=check['net'])


def _open(checks):
    return any('node' not in c or c['status'] == 'fail' for c in checks)


def _sense(graph, sense):
    """(nodes of the sense lines in read order, the pad each is read at, export record, checks)."""
    if sense['kind'] == 'pins':
        pins = [graph.pin(pin) for pin in sense['pins']]
        if _open(pins):
            return None, None, None, pins
        return (
            [c['node'] for c in pins],
            [c['pads'][0] for c in pins],
            dict(kind='pins', pins=[_at(c) for c in pins]),
            pins,
        )
    out, kinds = graph.pin(sense['out']), [is_kind(graph, ref, 'shift_register') for ref in sense['parts']]
    if _open([out]) or worst(kinds) != 'pass':
        return None, None, None, [out, *kinds]
    check = dict(what='shift_chain', out=sense['out'], parts=list(sense['parts']))
    chain, links, target, left = [], [], out['node'], list(sense['parts'])
    while left:  # the register whose serial output reaches what was read last: the pin, then each serial input
        found = None
        for ref in left:
            q = graph.terminal(ref, 'q')
            link = across(graph, graph.conducts(q['node'], target)) if 'node' in q else q
            if link['status'] != 'fail':
                found = ref
                break
        after = graph.terminal(found, 'ser') if found else None
        if found is None or (len(left) > 1 and 'node' not in after):
            return (
                None,
                None,
                None,
                [
                    out,
                    dict(
                        check,
                        chain=chain,
                        status='fail',
                        reason=(
                            f'No serial output of {", ".join(left)} reaches {target}'
                            if found is None
                            else f'{found} has no serial input for {", ".join(r for r in left if r != found)} to be read through'
                        ),
                    ),
                ],
            )
        chain.append(found)
        links.append(link)
        left.remove(found)
        target = after.get('node')
    bits, claims = [], []
    for ref in chain:
        inputs = [graph.terminal(ref, name) for name in graph.devices[ref].props['sequence']]
        if _open(inputs):
            return None, None, None, [out, *inputs]
        claims.append(
            graph.claim(ref, 'pads', [*(pad for c in inputs for pad in c['pads']), *graph.devices[ref].roles['q']])
        )
        bits += [
            dict(bit=len(bits) + i, ref=ref, input=c['role'], pad=c['pads'][0], node=c['node'])
            for i, c in enumerate(inputs)
        ]
    record = dict(kind='shift_register', out=_at(out), chain=chain, bits=len(bits), bytes=-(-len(bits) // 8))
    return (
        [bit['node'] for bit in bits],
        [out['pads'][0]] * len(bits),
        record,
        [out, *links, settle(dict(check, chain=chain, bits=bits, status='pass'), claims)],
    )


def _differences(derived, stated, axes):
    """What a traced map says against the stated one, as sentences that name the controls."""
    wrong = [c for c in stated if c in derived and derived[c] != stated[c]]
    exchanged, used = {}, set()
    for c in wrong:
        for d in wrong:
            if c < d and derived[c] == stated[d] and derived[d] == stated[c]:
                what = ' and '.join(
                    f'{axes[k]} {stated[c][k]} ↔ {stated[d][k]}' for k in (0, 1) if stated[c][k] != stated[d][k]
                )
                exchanged.setdefault(what, []).append(f'{c} and {d}')
                used |= {c, d}
    place = lambda where: f'{axes[0]} {where[0]}, {axes[1]} {where[1]}'
    return (
        [f'{", ".join(pairs)} are exchanged: {what}' for what, pairs in exchanged.items()]
        + [f'{c} is read at {place(derived[c])}, stated {place(stated[c])}' for c in wrong if c not in used]
        + [f'{c} is in no stated map entry' for c in derived if c not in stated]
    )


def _scan(graph, item):
    """(checks, traced map for export or None). Each switch is closed alone, every other switch open."""
    name, axes, way = item['name'], item['axes'], item['diode']
    drives = [graph.pin(pin) for pin in item['drive']]
    lines, read_at, sense, checks = _sense(graph, item['sense'])
    checks = [
        *drives,
        *checks,
        *(c for ref in item['switches'] if (c := is_kind(graph, ref, 'switch'))['status'] != 'pass'),
    ]
    if _open(drives) or lines is None:
        return checks, None
    derived, said = {}, []
    for ref in item['switches']:
        control, states = _control(ref), {'switch': 'off', ref: 'on'}
        hit = {
            forward: [
                (i, j)
                for i, d in enumerate(drives)
                for reached in [graph.reach(d['node'], states=states, maybe=False, reverse=not forward)]
                for j, line in enumerate(lines)
                if line in reached
            ]
            for forward in (True, False)
        }
        cells = (
            sorted(set(hit[True] + hit[False]))
            if way is None
            else hit[way == 'drive-to-switch'] or hit[way != 'drive-to-switch']
        )
        against = way is not None and not hit[way == 'drive-to-switch'] and bool(cells)
        if len(cells) != 1:
            said.append(
                f'{control} closes no path from a {axes[0]} to a {axes[1]}'
                if not cells
                else f'{control} joins ' + ' and '.join(f'{axes[0]} {i} to {axes[1]} {j}' for i, j in cells)
            )
            continue
        ((i, j),) = cells
        ends = (drives[i]['node'], lines[j]) if (way != 'switch-to-drive') != against else (lines[j], drives[i]['node'])
        path = across(graph, graph.conducts(*ends, states=states, directed=way is not None))
        checks.append(path)
        diodes = [step['ref'] for step in path.get('path', ()) if step['element'] == 'D']
        if against:
            said.append(
                f'{control} conducts from {axes[1]} {j} to {axes[0]} {i} only: its diode is reversed ({", ".join(diodes)})'
            )
        elif way is not None and (hit[way != 'drive-to-switch'] or not diodes):
            said.append(f'{control} conducts both ways between {axes[0]} {i} and {axes[1]} {j}: no diode on its path')
        else:
            derived[control] = [i, j]
    check = dict(what='scan_map', map=name, derived=derived, stated=item['stated'])
    if item['stated'] is None and not said:
        checks.append(
            dict(
                check,
                status='unverified',
                reason=f'No map is stated for {name}: give expect={{control: ({axes[0]}, {axes[1]})}}',
            )
        )
    else:
        said += _differences(derived, item['stated'] or {}, axes)
        checks.append(dict(check, status='fail' if said else 'pass', **({'reason': '. '.join(said)} if said else {})))
    entries = [
        dict(
            control=control,
            drive=i,
            bit=j,
            byte=j // 8,
            bit_in_byte=j % 8,
            drive_pad=drives[i]['pads'][0],
            read_pad=read_at[j],
        )
        for control, (i, j) in derived.items()
    ]
    return checks, dict(
        kind='scan_matrix', drive=[dict(index=i, **_at(d)) for i, d in enumerate(drives)], sense=sense, entries=entries
    )


def _encoder(graph, item):
    """(checks, the phases with their processor pins or None)."""
    part, kind = item['part'], is_kind(graph, item['part'], 'encoder')
    stated = {phase: graph.pin(item[phase]) for phase in _PHASES if item.get(phase)}
    checks = [kind, *stated.values()]
    if kind['status'] != 'pass' or _open(stated.values()):
        return checks, None
    ends = {role: graph.terminal(part, role) for role in graph.devices[part].roles}
    if _open(ends.values()):
        return [*checks, *ends.values()], None

    def link(roles, node):
        """The first path from one of the encoder's terminals to a node, else the failed check of the first."""
        found = [
            across(graph, graph.conducts(ends[role]['node'], node, directed=False)) for role in roles if role in ends
        ]
        return next((c for c in found if c['status'] != 'fail'), found[0] if found else None)

    pads = lambda phase: 'pad ' + '/'.join(ends[role]['pads'][0] for role in _PHASES[phase] if role in ends)
    reaches = {
        phase: [
            other for other, pin in stated.items() if (c := link(_PHASES[phase], pin['node'])) and c['status'] != 'fail'
        ]
        for phase in stated
    }
    said, used = [], set()
    for p in stated:
        for q in stated:
            if p < q and reaches[p] == [q] and reaches[q] == [p]:
                said.append(
                    f'{part} {_WORDS[p]} and {_WORDS[q]} are exchanged: {_WORDS[p]} ({pads(p)}) reaches {item[q]}, '
                    f'{_WORDS[q]} ({pads(q)}) reaches {item[p]}'
                )
                used |= {p, q}
    said += [
        f'{part} {_WORDS[p]} ({pads(p)}) reaches {", ".join(item[q] for q in reaches[p]) or "none of the stated pins"}, stated {item[p]}'
        for p in stated
        if p not in used and reaches[p] != [p]
    ]
    checks += [c for p, pin in stated.items() if (c := link(_PHASES[p], pin['node'])) and c['status'] != 'fail']
    if item['common']:  # the common contact, and the side of the push switch that is not on its pin
        held = [
            role
            for role in ('s1', 's2')
            if 'push' in stated and link((role,), stated['push']['node'])['status'] != 'fail'
        ]
        for role in ('c', *({'s1', 's2'} - set(held) if len(held) == 1 else ())):
            common = link((role,), item['common'])
            checks.append(
                dict(
                    common,
                    reason=f'{part} {"common" if role == "c" else "push"} (pad {ends[role]["pads"][0]}) does not reach '
                    f'{item["common"]}',
                )
                if common['status'] == 'fail'
                else common
            )
    roles = [role for p in stated for role in _PHASES[p]] + (['c'] if item['common'] else [])
    used = [
        pad for role in roles if role in ends for pad in ends[role]['pads']
    ]  # the map rests on the encoder's pad claim
    checks.append(
        settle(
            dict(
                what='encoder_map',
                map=item['name'],
                part=part,
                reaches=reaches,
                status='fail' if said else 'pass',
                **({'reason': '. '.join(said)} if said else {}),
            ),
            [graph.claim(part, 'pads', used)],
        )
    )
    return checks, dict(
        kind='encoder', part=part, entries=[dict(control=phase, **_at(pin)) for phase, pin in stated.items()]
    )


_MAPS = dict(scan_matrix=_scan, encoder=_encoder)


@evaluator(MAPS_KEY)
def evaluate_maps(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per declared control map; evidence['derived'] is the traced map, as export() writes it."""
    rows = []
    for item in items:
        checks, derived = _MAPS[item['map']](graph, item)
        rows.append(
            row(
                graph,
                item['id'],
                checks,
                map=item['name'],
                kind=item['map'],
                derived=derived,
                expected={k: v for k, v in item.items() if k not in ('id', 'map', 'name')},
            )
        )
    return rows


# ---- Part 8: the export for firmware ----


def export(name: str, graph: Graph, items: Iterable[Report], directory: str | Path) -> Report:
    """Write NAME-control-map.json (schema pcbdc-control-map/1) and NAME-control-map.h from the maps traced on the
    graph: the netlist digests, and per entry the processor pad, the drive index and the bit and byte read. A map
    whose row does not pass is not exported (DesignError): firmware gets the map that was checked. Returns the data."""
    rows = evaluate_maps(graph, items)
    open_ = [f'{r["id"]} ({r["status"]}): {r["reason"]}' for r in rows if r['status'] != 'pass']
    if open_ or not rows:
        raise DesignError(f'{name}: no control map is exported: ' + ('; '.join(open_) or 'none is declared'))
    data = dict(
        schema=SCHEMA,
        system=name,
        netlists={
            path or name: dict(board=n.board, variant=n.variant, stage=n.stage, sha256=n.sha256)
            for path, n in graph.netlists.items()
        },
        maps={r['evidence']['map']: dict(row=r['id'], **r['evidence']['derived']) for r in rows},
    )
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f'{name}-control-map.json').write_text(json.dumps(data, indent=1) + '\n')
    (directory / f'{name}-control-map.h').write_text(header(data))
    return data


def header(data: Report) -> str:
    """The C header of an exported control map: counts, pads and one X-macro list per scan matrix."""
    c = lambda text: re.sub(r'\W', '_', str(text)).upper()
    guard = f'{c(data["system"])}_CONTROL_MAP_H'
    out = [
        f'/* {data["system"]}: control map ({data["schema"]}), written by pcbdc.circuit.system from the checked wiring. Do not edit.',
        *(f'   netlist {path}: {n["board"]} {n["stage"]} sha256 {n["sha256"]}' for path, n in data['netlists'].items()),
        '*/',
        f'#ifndef {guard}',
        f'#define {guard}',
    ]
    for name, found in data['maps'].items():
        if found['kind'] == 'encoder':
            out += [
                '',
                f'/* {name}: rotary encoder {found["part"]} */',
                *(f'#define {c(name)}_{c(e["control"])}_PAD "{e["pad"]}"  /* {e["pin"]} */' for e in found['entries']),
            ]
            continue
        sense = found['sense']
        read = (
            f'read at pad {sense["out"]["pad"]} through {", ".join(sense["chain"])}'
            if sense['kind'] == 'shift_register'
            else 'read at pins'
        )
        out += [
            '',
            f'/* {name}: scan matrix; drive pads {", ".join(d["pad"] for d in found["drive"])}; {read} */',
            f'#define {c(name)}_DRIVE_COUNT {len(found["drive"])}',
            f'#define {c(name)}_SENSE_BITS {sense["bits"] if "bits" in sense else len(sense["pins"])}',
            '/* X(control, drive index, bit read (0: the first), byte, bit in byte) */',
            f'#define {c(name)}_MAP(X) \\',
            ' \\\n'.join(
                f'    X({c(e["control"])}, {e["drive"]}, {e["bit"]}, {e["byte"]}, {e["bit_in_byte"]})'
                for e in found['entries']
            ),
        ]
    return '\n'.join([*out, '', f'#endif /* {guard} */', ''])


@report_section('maps')
def _maps(subject, rows):
    """The traced control maps of a board or system, one line per entry."""
    found = [(r['evidence']['map'], r['evidence']['derived']) for r in rows if r['evidence'].get('derived')]
    return [
        dict(
            map=name,
            control=e['control'],
            drive=e.get('drive', ''),
            drive_pad=e.get('drive_pad', ''),
            bit=e.get('bit', ''),
            byte=e.get('byte', ''),
            read_pad=e.get('read_pad', e.get('pad')),
        )
        for name, derived in found
        for e in derived['entries']
    ] or None
