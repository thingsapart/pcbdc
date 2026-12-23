# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Components: a reusable circuit, split into a general definition and a board-specific integration.

Design note: docs/components.md.

A *definition* says what the circuit is and what it offers, on any board: its parts and values, the
nets inside it, its terminals (the nets it shares with the rest of a board) and typed ports, and the
facts that hold wherever it is used (pull defaults, series parts, converter paths, ratings, decoupling
limits). It names nothing on a board and holds no coordinates.

    @component('current-limited switch', terminals=dict(vin='5 V in', gnd='ground', en='enable', out='limited output'))
    def limited_switch(c, *, limit='51k'):
        n = c.nets
        c.add('U', AP22653).pins(**{'1': n.vin, '2': n.gnd, '3': n.en, '4': None, '5': n.ILIM, '6': n.out})
        c.add('R_ILIM', R(limit)).pins(**{'1': n.ILIM, '2': n.gnd})
        c.pulled('U.3', 'down', reason='switch defaults off')

An *integration* puts one definition on one board: an instance name (it prefixes references and inner
nets), the board nets on its terminals, where its parts go, and afterwards whatever is particular to
this board: a processor's pin functions, cells with their copper, links, budgets.

    host = board.integrate(limited_switch(limit='51k'), 'HOST', nets,
                           connect=dict(vin='5V_SYS', gnd='GND', en='HOST_5V_EN', out='HOST_VBUS'),
                           place={'U': At(90, 30, 0)}, where=region(HOST), module='usb/host')
    host.cell('U', {'R_ILIM': (1.1, 3.2, 270)}, reason='limit resistor at its pin')

Inside a definition and on the board, parts and nets go by their local names ('U', 'R_ILIM', 'ILIM');
the integration maps them to references (U_HOST, R_HOST_ILIM) and nets (HOST_ILIM). A definition may
integrate other definitions (c.integrate), which gives nested local names ('SW.U').

Each integration is one checked requirement, 'component:NAME', evaluated on the source netlist:
every bound terminal is used by the component, and every inner net stays inside it, so anything the
board attaches must go through a declared terminal.

The names a reader needs: `component` (the decorator that makes a `Definition`), `Board.integrate`
(implemented by `integrate` here), and `Integration`, which is both the `c` a definition's body receives
and the object `Board.integrate` returns.

Parts
  1. Defining a component: Definition, component
  2. Putting a definition on a board: integrate, Integration
  3. The nets a definition sees
  4. The check and the record: findings, summary, markdown
"""

from __future__ import annotations

import inspect
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, Self

from pcbdc.board import DesignError, Net

if TYPE_CHECKING:
    from pcbdc.board import Board, Component, Layer, NetRef, PinRef, Placement, Point, Pose, Rect, Report
    from pcbdc.circuit.devices import Device
    from pcbdc.circuit.spec import Expect, Local
    from pcbdc.functions import Function, Instance, Part, Port
    from pcbdc.physical import Exclusion


class NetNamespace(Protocol):
    """Where an integration finds the board net for a name (`nets` of Board.integrate): a dict of nets, or
    any object with `namespace[name]`, such as one that creates the net on first use."""

    def __getitem__(self, name: str, /) -> Net: ...


# ---- Part 1: defining a component -------------------------------------------------------------------------------
class Definition:
    """What a component is. build(c, **params) adds the parts through the integration c."""

    def __init__(
        self,
        name: str,
        build: Callable[..., object],
        *,
        terminals: Mapping[str, str],
        optional: Iterable[str] = (),
        params: Mapping[str, Any] | None = None,
    ) -> None:
        self.name, self.build, self.params = name, build, dict(params or {})
        self.terminals = dict(terminals)
        self.optional = tuple(optional)
        self.doc = inspect.getdoc(build) or ''
        bad = [t for t in self.terminals if not t.isidentifier()] + [
            t for t in self.optional if t not in self.terminals
        ]
        if not name or bad:
            raise DesignError(
                f'Component definition {name!r}: terminals must be identifiers and optional ones declared: {bad}'
            )
        accepted = inspect.signature(build).parameters
        if not any(p.kind is p.VAR_KEYWORD for p in accepted.values()):
            unknown = sorted(set(self.params) - set(accepted))
            if unknown:
                raise DesignError(f'Component definition {name!r}: unknown parameters {unknown}')

    def __call__(self, **params: Any) -> Definition:
        """The same definition with parameters set (values, options)."""
        return Definition(
            self.name, self.build, terminals=self.terminals, optional=self.optional, params={**self.params, **params}
        )


def component(
    name: str, *, terminals: Mapping[str, str], optional: Iterable[str] = ()
) -> Callable[[Callable[..., object]], Definition]:
    """Decorator: the function below is the definition's body."""
    return lambda build: Definition(name, build, terminals=terminals, optional=optional)


# ---- Part 2: putting a definition on a board ----------------------------------------------------------------------
def integrate(
    board: Board,
    definition: Definition,
    name: str,
    nets: NetNamespace | None = None,
    *,
    connect: Mapping[str, NetRef | None] | None = None,
    place: Mapping[str, Placement] | None = None,
    where: Placement | None = None,
    module: str | None = None,
    refs: Mapping[str, str] | None = None,
    net_names: Mapping[str, str] | None = None,
    group: str | None = None,
    layout: bool = False,
) -> Integration:
    """Board.integrate: put a definition on the board. See the module docstring."""
    if not isinstance(definition, Definition):
        raise DesignError('integrate() needs a component definition')
    if any(x.name == name for x in board._components()):
        raise DesignError(f'Duplicate component instance {name}')
    namespace = nets if nets is not None else _BoardNets(board)
    integration = Integration(
        board,
        definition,
        name,
        namespace,
        connect=connect,
        place=place,
        where=where,
        module=module,
        refs=refs,
        net_names=net_names,
        layout=layout,
    )
    integration._build()
    if group:
        integration.group(group)
    return integration


class Integration:
    """One definition on one board. Passed to the definition's body as `c` and returned by Board.integrate.

    Its methods, in the order they appear: what a definition's body does (add parts, name nets, export
    ports, integrate inner components), local names to board names, the main part's pins, circuit intent,
    board intent, layout, and the record of what was built."""

    def __init__(
        self,
        board: Board,
        definition: Definition,
        name: str,
        namespace: NetNamespace,
        *,
        connect: Mapping[str, NetRef | None] | None,
        place: Mapping[str, Placement] | None,
        where: Placement | None,
        module: str | None,
        refs: Mapping[str, str] | None,
        net_names: Mapping[str, str] | None,
        parent: Integration | None = None,
        layout: bool = False,
    ) -> None:
        self.board, self.definition, self.name, self.parent = board, definition, name, parent
        self.path: tuple[str, ...] = (*(parent.path if parent else ()), name)
        self.label = '_'.join(self.path)
        self.module = module or self.label.lower()
        self._namespace, self._place, self._where = namespace, dict(place or {}), where
        self._refs, self._net_names = dict(refs or {}), dict(net_names or {})
        self.parts: dict[str, Instance] = {}
        self.inner: dict[str, Net] = {}
        self.ports: dict[str, Port] = {}
        self.children: dict[str, Integration] = {}
        self._main = None
        self._layout, self._reference_cells, self._reference_escapes = layout, [], []
        if not name or not all(piece.isidentifier() for piece in name.split('_') if piece):
            raise DesignError(f'Component instance needs a name made of letters, digits and underscores: {name!r}')
        connect = dict(connect or {})
        unknown = sorted(set(connect) - set(definition.terminals))
        missing = sorted(t for t in definition.terminals if t not in connect and t not in definition.optional)
        if unknown or missing:
            raise DesignError(
                f'{self.label} ({definition.name}): unknown terminals {unknown}, unconnected terminals {missing}'
            )
        self.terminals: dict[str, Net | None] = {}
        for terminal in definition.terminals:
            net = connect.get(terminal)
            if isinstance(net, str):
                net = parent.net(net) if parent else namespace[net]
            if net is not None and not isinstance(net, Net):
                raise DesignError(f'{self.label}.{terminal}: connect a net, a net name or None')
            self.terminals[terminal] = net

    # ---- what a definition's body does ----------------------------------------------------------------------
    @property
    def nets(self) -> _Nets:
        """The component's nets by local name: c.nets.vin (a terminal), c.nets.ILIM (an inner net)."""
        return _Nets(self)

    def net(self, name: NetRef) -> Net | None:
        """A terminal's board net, or the inner net of this name (created on first use as LABEL_NAME)."""
        if isinstance(name, Net):
            return name
        if name in self.terminals:
            return self.terminals[name]
        if name not in self.inner:
            self.inner[name] = self._namespace[self._net_names.get(name, f'{self.label}_{name}')]
        return self.inner[name]

    def add(
        self,
        local: str,
        part: Part,
        *,
        value: str | None = None,
        footprint: str | None = None,
        module: str | None = None,
        side: str = 'F',
        population: str | None = None,
        at: Placement | None = None,
    ) -> Instance:
        """Add a part under a local name. Its reference and placement come from the integration; `module`
        names a sub-group of the integration's module ('bypass' -> 'audio/codec-bypass')."""
        if local in self.parts or local in self.children or '.' in local:
            raise DesignError(f'{self.label}: duplicate or dotted local part name {local}')
        where = at if at is not None else self._place.get(local, self._where)
        if where is None:
            raise DesignError(f'{self.label}: no placement for {local}; give place={{{local!r}: ...}} or where=')
        instance = self.board.add(
            part,
            self.ref(local, new=True),
            where,
            self.module + ('-' + module if module else ''),
            value=value,
            footprint=footprint,
            side=side,
            population=population,
        )
        self.parts[local] = instance
        return instance

    def main(self, local: str) -> Instance:
        """Name the part the component is built around (a processor, a converter IC): the integration's
        pins(), use() and port attributes go to it."""
        self._main = self._find(local)[0].parts[local.rpartition('.')[2]]
        return self._main

    def export(self, name: str, port: Port) -> Port:
        """Offer a typed port of an inner part as a port of the component."""
        if name in self.ports or name in self.definition.terminals:
            raise DesignError(f'{self.label}: duplicate port or terminal name {name}')
        self.ports[name] = port
        return port

    def integrate(
        self,
        definition: Definition,
        name: str,
        *,
        connect: Mapping[str, NetRef | None],
        place: Mapping[str, Placement] | None = None,
        where: Placement | None = None,
        module: str | None = None,
        refs: Mapping[str, str] | None = None,
        net_names: Mapping[str, str] | None = None,
    ) -> Integration:
        """A component inside this one. connect: {its terminal: one of this component's nets, by name or as a net}."""
        if name in self.children or name in self.parts:
            raise DesignError(f'{self.label}: duplicate local name {name}')
        prefix = name + '.'
        inherited = {k[len(prefix) :]: v for k, v in self._place.items() if k.startswith(prefix)}
        child = Integration(
            self.board,
            definition,
            name,
            self._namespace,
            connect=connect,
            place={**inherited, **(place or {})},
            where=where if where is not None else self._where,
            module=module or self.module,
            refs={**{k[len(prefix) :]: v for k, v in self._refs.items() if k.startswith(prefix)}, **(refs or {})},
            net_names=net_names,
            parent=self,
            layout=self._layout,
        )
        self.children[name] = child
        return child._build()

    def _build(self):
        """Run the definition's body, apply its reference layout when asked, and register the requirement."""
        if self.parent is None:
            self.board._components().append(self)
        self.definition.build(self, **self.definition.params)
        if self._layout:
            for owner, slots, layout in self._reference_cells:
                self.cell(owner, slots, follow=True, **layout)
            for local, room in self._reference_escapes:
                self.escape_room(local, **room)
        if not self.parts and not self.children:
            raise DesignError(f'{self.label} ({self.definition.name}): a component needs at least one part')
        self.board.requirement(
            'component:' + self.label,
            'hard',
            f'{self.label} ({self.definition.name}): terminals used, inner nets stay inside',
            check='netlist',
        )
        if self.parts:
            self.board.functional_block('/'.join(self.path).lower(), *(i.ref for i in self.parts.values()))
        return self

    # ---- local names to board names -------------------------------------------------------------------------
    def _find(self, local):
        """(integration, local name) that owns a possibly dotted local name."""
        owner = self
        *path, leaf = local.split('.')
        for step in path:
            if step not in owner.children:
                raise DesignError(f'{owner.label}: no inner component {step}')
            owner = owner.children[step]
        return owner, leaf

    def ref(self, local: str, *, new: bool = False) -> str:
        """Reference designator of a local part name: CLASS_ROLE in the instance LABEL is CLASS_LABEL_ROLE."""
        owner, leaf = self._find(local)
        if owner is not self:
            return owner.ref(leaf, new=new)
        if not new:
            if leaf not in self.parts:
                raise DesignError(f'{self.label}: no part {leaf}')
            return self.parts[leaf].ref
        if leaf in self._refs:
            return self._refs[leaf]
        cls, _, role = leaf.partition('_')
        return '_'.join(piece for piece in (cls, self.label, role) if piece)

    def pin(self, local: str) -> PinRef:
        """'U.3' -> 'U_LABEL.3' (the pad is the piece after the last dot)."""
        part, sep, pad = str(local).rpartition('.')
        if not sep:
            raise DesignError(f'{self.label}: expected PART.PAD, got {local}')
        return f'{self.ref(part)}.{pad}'

    def part(self, local: str) -> Instance:
        """The placed pcbdc.functions instance of a local part."""
        owner, leaf = self._find(local)
        if leaf not in owner.parts:
            raise DesignError(f'{owner.label}: no part {leaf}')
        return owner.parts[leaf]

    def __getitem__(self, name: str) -> Integration:
        """An inner component by its local name: host['SW']."""
        if name not in self.children:
            raise DesignError(f'{self.label}: no inner component {name}')
        return self.children[name]

    def refs(self) -> list[str]:
        """Every reference of the component, inner components included."""
        return [i.ref for i in self.parts.values()] + [r for child in self.children.values() for r in child.refs()]

    def __getattr__(self, name: str) -> Port:
        """An exported port, or a port of the main part: host.usb."""
        if name.startswith('_'):
            raise AttributeError(name)
        ports = self.__dict__.get('ports', {})
        if name in ports:
            return ports[name]
        main = self.__dict__.get('_main')
        if main is not None and name in main.ports:
            return main.ports[name]
        raise AttributeError(f'{self.__dict__.get("label", "component")}: no port {name}')

    # ---- the main part: pins and pin functions --------------------------------------------------------------
    def _need_main(self):
        """The main part; an error when the definition names none."""
        if self._main is None:
            raise DesignError(f'{self.label}: the definition names no main part')
        return self._main

    def pins(self, **bindings: Net | None) -> Self:
        """Bind pads of the main part: the pin assignment a board gives a processor."""
        self._need_main().pins(**bindings)
        return self

    def leave_open(self) -> Self:
        """Every pad of the main part that is still unbound becomes an explicit no-connect."""
        component = self._need_main().component
        component.pins(**{pad: None for pad in component.pin_map if pad not in component.connections})
        return self

    def use(self, name: str, function: Function, **options: Any) -> Port:
        """Give selectable pads of the main part a function (pcbdc.functions Instance.use)."""
        return self._need_main().use(name, function, **options)

    def unused(self, *names: str) -> Self:
        """Declare ports of the main part unused on this board."""
        self._need_main().unused(*names)
        return self

    def swap_members(self, *names: str) -> tuple[str, tuple[int | str, ...]]:
        """(reference, pads) of interchangeable ports of the main part, for a pin swap group."""
        return self._need_main().swap_members(*names)

    # ---- circuit intent, with local names (pcbdc/circuit) ---------------------------------------------------
    @property
    def circuit(self) -> Local:
        """Board.circuit as the definition sees it: local parts, PART.ROLE pins, terminals and inner nets."""
        from pcbdc.circuit.spec import Local

        return Local(self)

    @property
    def expect(self) -> Expect:
        """c.expect.CONTRACT(...): Board.expect with local names. The row is named by the board reference,
        which carries the instance name."""
        return self.circuit.expect

    def device(self, local: str | Iterable[str] | Callable[[Component], bool], device: Device) -> Self:
        """Board.device for a local part, several, or a predicate on the Components of this integration."""
        self.circuit.device(local, device)
        return self

    # ---- board intent, with local names ---------------------------------------------------------------------
    # Each method below is the Board method of the same name with local part names and 'PART.PAD' pins.
    def series(self, *locals_: str) -> Self:
        """Two-terminal parts a signal passes through (Board.series)."""
        self.board.series(*(self.ref(l) for l in locals_))
        return self

    def pulled(self, pin: str, direction: str, **kw: Any) -> Self:
        """The net at a pin carries a resistor to a supply ('up') or to ground ('down') (Board.pulled)."""
        self.board.pulled(self.pin(pin), direction, **kw)
        return self

    def rated(self, pin: str, **kw: Any) -> Self:
        """The supply voltage at a pin lies within the part's rated range (Board.rated)."""
        self.board.rated(self.pin(pin), **kw)
        return self

    def decouple(self, pin: str, cap: str, **kw: Any) -> Self:
        """A capacitor sits within a distance of the supply pin it serves (Board.decouple)."""
        self.board.decouple(self.pin(pin), self.ref(cap), **kw)
        return self

    def pin_proximity(self, id: str, a: str, b: str, **kw: Any) -> Self:
        """Two pins are placed near each other and checked (Board.pin_proximity); the id gains the instance name."""
        self.board.pin_proximity(f'{id}:{self.label}', self.pin(a), self.pin(b), **kw)
        return self

    def power_convert(self, local: str, input: str | int, output: str | int, **kw: Any) -> Self:
        """A current path through a part from its input pin to its output pin (Board.power_convert)."""
        self.board.power_convert(self.ref(local), input, output, **kw)
        return self

    def power_series(self, local: str, input: str | int = '1', output: str | int = '2', **kw: Any) -> Self:
        """A two-terminal series element in a power path: fuse, inductor, ferrite (Board.power_series)."""
        self.board.power_series(self.ref(local), input, output, **kw)
        return self

    def power_load(self, pin: str, amps: float | dict[str, float | tuple[float, float]], **kw: Any) -> Self:
        """The current drawn at a pin (Board.power_load)."""
        self.board.power_load(self.pin(pin), amps, **kw)
        return self

    def limit_resistor(self, local: str, formula: Callable[[float], float], **kw: Any) -> Self:
        """Board.limit_resistor for a local resistor; load= stays a board 'REF.PIN' (use pin() for a local one)."""
        self.board.limit_resistor(self.ref(local), formula, **kw)
        return self

    def dissipation(self, local: str, **kw: Any) -> Self:
        """A converter's loss times its thermal resistance stays under a temperature (Board.dissipation)."""
        self.board.dissipation(self.ref(local), **kw)
        return self

    def hand_assembled(self, *locals_: str) -> Self:
        """Fitted by hand: kept out of the assembly BOM and position files."""
        for local in locals_:
            ref = self.ref(local)
            self.board.sourcing(ref, kind='hand_assembly')
            self.board.assembly_flags(ref, exclude_from_bom=True, exclude_from_position_files=True)
        return self

    def no_assembly(self, *locals_: str) -> Self:
        """Bare copper (test pads): no BOM line and no position."""
        for local in locals_:
            self.board.assembly_flags(self.ref(local), exclude_from_bom=True, exclude_from_position_files=True)
        return self

    # ---- layout, with local names ---------------------------------------------------------------------------
    def place(self, local: str, placement: Placement) -> Self:
        """Move one part: the placement of a part is a matter of the integration."""
        self.board.components[self.ref(local)].placement = placement
        return self

    def group(self, reason: str, *, name: str | None = None, only: Iterable[str] | None = None) -> Self:
        """Keep the component's parts together when placing (Board.functional_group)."""
        members = [self.ref(l) for l in only] if only else self.refs()
        self.board.functional_group(name or self.label.lower(), *members, reason=reason)
        return self

    def owns(self, owner: str, *members: str) -> Self:
        """Support parts that belong to an owner part when placing (Board.owns)."""
        self.board.owns(self.ref(owner), *(self.ref(m) for m in members))
        return self

    def exclude(self, region: Exclusion, *, anchor: str) -> Self:
        """A keep-out region (copper, parts, RF or enclosure) positioned relative to a local part (Board.exclude)."""
        self.board.exclude(region, anchor=self.ref(anchor))
        return self

    def fanout(self, local: str, **kw: Any) -> Self:
        """A declared pin escape pattern for one package (Board.fanout)."""
        self.board.fanout(self.ref(local), **kw)
        return self

    def allow_via_in_pad(self, local: str, pins: Iterable[str | int], **kw: Any) -> Self:
        """Same-net vias may sit inside these pads of a part (Board.allow_via_in_pad)."""
        self.board.allow_via_in_pad(self.ref(local), pins, **kw)
        return self

    def allow_overhang(self, local: str, **kw: Any) -> Self:
        """A part may reach over the board edge by a stated amount (Board.allow_overhang)."""
        self.board.allow_overhang(self.ref(local), **kw)
        return self

    def escape_room(self, local: str, **kw: Any) -> Self:
        """A band in front of a part's pad rows stays free for its pins to escape (Board.escape_room)."""
        self.board.escape_room(self.ref(local), **kw)
        return self

    def cell(
        self,
        owner: str,
        slots: Mapping[str, Pose],
        *,
        reason: str,
        tracks: Iterable[tuple[NetRef, float, Sequence[Point]] | tuple[NetRef, float, Sequence[Point], Layer]] = (),
        vias: Iterable[tuple[NetRef, float, float, float, float]] = (),
        keepouts: Iterable[Rect] = (),
        copper_keepouts: Iterable[tuple] = (),
        area: Rect | str | None = None,
        exits: Iterable[str] = (),
        follow: bool = False,
    ) -> Self:
        """Board.cell with local names: slots {local part: (dx, dy, rotation)}, track and via nets as terminal
        or inner-net names (or nets), exits as local 'PART.PAD', copper keep-out members as local names."""
        self.board.cell(
            self.ref(owner),
            {self.ref(local): slot for local, slot in slots.items()},
            reason=reason,
            tracks=[(self.net(t[0]), *t[1:]) for t in tracks],
            vias=[(self.net(v[0]), *v[1:]) for v in vias],
            keepouts=keepouts,
            copper_keepouts=[(k[0], k[1], self.ref(k[2])) if len(k) == 3 else tuple(k) for k in copper_keepouts],
            area=area,
            exits=tuple(self.pin(e) for e in exits),
            follow=follow,
        )
        return self

    def reference_cell(self, owner: str, slots: Mapping[str, Pose], *, reason: str, **layout: Any) -> Self:
        """In a definition: the circuit's own layout around one of its parts, as Board.cell takes it (owner
        frame at rotation 0, local names; area, keepouts, tracks, vias, exits as there). It holds on any
        board, like a datasheet layout: a converter's switching loop, a regulator's capacitors at its pins.
        A board takes the reference layout of a component with integrate(..., layout=True); the members
        of its cells then follow their owner anywhere on the board. Without it the layout is only recorded,
        and the board lays the parts out itself."""
        owner_at, _ = self._find(owner)
        if owner_at is not self:
            raise DesignError(f'{self.label}: a reference cell is declared by the component that owns {owner}')
        for local in slots:
            self.ref(local)
        self._reference_cells.append((owner, dict(slots), dict(layout, reason=reason)))
        return self

    def reference_escape_room(self, local: str, *, reason: str, **room: Any) -> Self:
        """In a definition: the pin escape room one of its parts needs on any board (Board.escape_room),
        applied with the reference cells by integrate(..., layout=True)."""
        self.ref(local)
        self._reference_escapes.append((local, dict(room, reason=reason)))
        return self

    # ---- the record -----------------------------------------------------------------------------------------
    def all(self) -> list[Integration]:
        """This integration and every inner one."""
        return [self] + [x for child in self.children.values() for x in child.all()]

    def summary(self) -> Report:
        """What was built, as plain data for reports and the compiled design's intent."""
        return dict(
            name=self.label,
            definition=self.definition.name,
            doc=self.definition.doc.split('\n\n')[0],
            params={k: _plain(v) for k, v in self.definition.params.items()},
            module=self.module,
            parent=self.parent.label if self.parent else None,
            parts={local: i.ref for local, i in self.parts.items()},
            terminals={t: getattr(net, 'name', None) for t, net in self.terminals.items()},
            nets={local: net.name for local, net in self.inner.items()},
            ports={name: port.label for name, port in self.ports.items()},
            main=self._main.ref if self._main is not None else None,
            components=[child.label for child in self.children.values()],
            **(
                dict(
                    reference_layout=dict(
                        applied=bool(self._layout),
                        escape_rooms=[local for local, _ in self._reference_escapes],
                        cells=[dict(owner=owner, parts=sorted(slots)) for owner, slots, _ in self._reference_cells],
                    )
                )
                if self._reference_cells or self._reference_escapes
                else {}
            ),
        )


# ---- Part 3: the nets a definition sees -------------------------------------------------------------------------
class _Nets:
    """Nets as a definition sees them: terminals by their declared names, anything else an inner net."""

    def __init__(self, owner):
        object.__setattr__(self, '_owner', owner)

    def __getitem__(self, name):
        return self._owner.net(name)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return self._owner.net(name)

    def get(self, name):
        """A terminal's net, or None when an optional terminal is not connected."""
        return self._owner.net(name)


class _BoardNets:
    """The net namespace used when Board.integrate is given none: board nets by their plain names, created
    on first use."""

    def __init__(self, board):
        self.board = board

    def __getitem__(self, name):
        return self.board.nets[name] if name in self.board.nets else self.board.net(name)


# ---- Part 4: the check and the record ---------------------------------------------------------------------------
def findings(board: Board) -> list[Report]:
    """Rows {id, status, reason, evidence} for the 'component:NAME' requirements, from the source netlist."""
    members = defaultdict(set)  # net name -> {(ref, pad)}
    for ref, part in board.components.items():
        for pad, net in part.connections.items():
            if net is not None:
                members[net.name].add((ref, pad))
    rows = []
    for top in getattr(board, '_component_list', []):
        for x in top.all():
            own = set(x.refs())
            problems = _boundary_problems(x, own, members)
            rows.append(
                dict(
                    id='component:' + x.label,
                    status='fail' if problems else 'pass',
                    reason='; '.join(problems)
                    if problems
                    else f'{len(own)} part(s), {sum(n is not None for n in x.terminals.values())} terminal(s), '
                    f'{len(x.inner)} inner net(s)',
                    evidence=dict(x.summary(), problems=problems),
                )
            )
    return rows


def _boundary_problems(x, own, members):
    """Where one integration breaks its boundary: a terminal none of its pads uses, an inner net that
    reaches a pad outside (or fewer than two pads), a terminal bound to one of its own inner nets.
    own: the component's references. members: {net name: {(ref, pad)}} of the whole board."""
    problems = []
    for terminal, net in x.terminals.items():
        if net is None:
            continue
        if not any(ref in own for ref, _ in members[net.name]):
            problems.append(f'terminal {terminal} is on {net.name}, which no pad of the component uses')
    for local, net in x.inner.items():
        pads = members[net.name]
        outside = sorted(f'{ref}.{pad}' for ref, pad in pads if ref not in own)
        if outside:
            problems.append(
                f'inner net {local} ({net.name}) is also on {", ".join(outside)}: connect through a terminal'
            )
        elif len(pads) < 2:
            only = ', '.join(f'{ref}.{pad}' for ref, pad in sorted(pads)) or 'no pad'
            problems.append(f'inner net {local} ({net.name}) reaches only {only}')
    shared = [
        t for t, net in x.terminals.items() if net is not None and any(net is other for other in x.inner.values())
    ]
    if shared:
        problems.append(f'terminals bound to an inner net of the same component: {shared}')
    return problems


def summary(board: Board) -> list[Report]:
    """The summary of every integration on the board, inner ones after their parent."""
    return [x.summary() for top in getattr(board, '_component_list', []) for x in top.all()]


def markdown(board: Board) -> str:
    """A table of the board's components: definition, parts, terminals."""
    lines = ['| Component | Definition | Parts | Terminals |', '|---|---|---|---|']
    for item in summary(board):
        terminals = ', '.join(f'{t} = {(net or "open").split(":", 1)[-1]}' for t, net in item['terminals'].items())
        lines.append(
            f'| {"↳ " if item["parent"] else ""}{item["name"]} | {item["definition"]} | '
            f'{", ".join(item["parts"].values()) or "-"} | {terminals} |'
        )
    return '\n'.join(lines) + '\n'


def _plain(value):
    """A parameter as report data: primitives as they are, anything else as text that is the same in every run."""
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return re.sub(r' at 0x[0-9a-fA-F]+>', '>', repr(value))
