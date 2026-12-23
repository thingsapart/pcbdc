# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Functions on pins: interfaces, parts made of a package and functions, the wiring check and its receipts.

Design note: docs/functions-and-parts.md. A part declares which pads carry which signal of which
interface. A board wires those ports to nets and names the ports that belong together (Board.connect).
The check then verifies, from the source netlist alone, that each function is completely wired, that
mated ports meet signal for signal (through declared series parts), that a pad with a selectable function
can carry the signal it was given, and that the circuitry an interface implies (pull-ups, decoupling, a
declared differential pair) exists. Nothing is inferred from reference designators or values: a resistor
is a part of kind 'resistor', a supply net is a net on a declared supply pin.

    FLASH = Part('W25Q128', 'Package_SO:SOIC-8', range(1, 9), nc=(3, 7),
                 functions=dict(bus=SPI.peripheral(cs=1, miso=2, mosi=5, sck=6), supply=Supply(vdd=8, gnd=4)))

    flash = board.add(FLASH, 'U2', At(15, 5), 'memory')                  # an Instance; flash.bus is a Port
    flash.supply.on(vdd=nets['3V3'], gnd=nets['GND'])
    spi = mcu.use('spi', SPI.controller(sck='P2', mosi='P3', miso='P0', cs='P1'), instance=0)
    board.connect('flash', spi, flash.bus)                               # requirement 'function:flash'
    rows = findings(board)                                               # or board.function_report()

The names a reader needs: `Part` and the standard interfaces (`SPI`, `I2C`, `UART`, `USB2`, `SDIO`, `I2S`,
`SWD`, `ADC`, `Supply`, `Ground`, and `Lines` for loose signals) to describe a part; `Interface` to define
another interface; `findings(board)` for the check rows; `collect(board)`, `markdown(data)` and
`write(board, directory)` for the receipts, the report of what the check looked at:

    python -m pcbdc.functions BOARD [-o DIRECTORY]     writes BOARD-receipts.md and .json

The checks read netlist facts only. Voltage levels and currents are recorded on functions as parameters
and are not checked. Supply pads have the 'passive' pin role in the compiled design.

Parts
  1. Interfaces: signal directions, Interface, Function, Lines, the circuitry an interface implies
  2. The standard interfaces
  3. Parts on a board: Part, Port, Instance, Registry
  4. The check: findings
  5. Steps of the check
  6. Receipts: collect, markdown, write
  7. Steps of the receipts
"""

from __future__ import annotations

import copy
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, Self

from pcbdc.board import DesignError, Pin

if TYPE_CHECKING:
    from pcbdc.board import Board, Component, Net, Report
    from pcbdc.circuit.devices import Device, Evidence

# ---- Part 1: interfaces -----------------------------------------------------------------------------------------
# Signal directions, as seen from the first role of an interface.
OUT, IN, BIDIR, OD, PWR, GND, PASSIVE, ANALOG = (
    'out',
    'in',
    'bidir',
    'open_drain',
    'power',
    'ground',
    'passive',
    'analog',
)
_IR_ROLE = {OUT: 'output', IN: 'input', BIDIR: 'bidirectional', OD: 'open_collector'}  # pin role in the compiled design
_FLIP = {OUT: IN, IN: OUT}
WIRE = 'wire'  # role of pass-through contacts (connector, protection array): no direction of their own


class Interface:
    """A named set of signals.

    signals: {name: direction} or {name: (direction, width)} as seen from the first role; the second role
    sees OUT and IN reversed. cross: {signal: partner signal} for single-role interfaces whose ports meet
    crossed (UART). fanout: 'point' (two ends), 'bus' (one first-role port, any number of others) or
    'none' (nothing to mate: supplies, loose lines). mux: {role: (kind, {signal: table role})} names how a
    pin-function table knows this interface. swappable: the signals are interchangeable among themselves.
    """

    def __init__(
        self,
        name: str,
        signals: Mapping[str, str | tuple[str, int]],
        *,
        roles: Iterable[str] = ('node',),
        cross: Mapping[str, str] | None = None,
        fanout: str = 'none',
        optional: Iterable[str] = (),
        implies: Iterable[PullUp | Decouple | DiffPair] = (),
        swappable: bool = False,
        mux: Mapping[str, tuple[str, dict[str, str | None]]] | None = None,
    ) -> None:
        self.name, self.roles, self.cross, self.fanout = name, tuple(roles), dict(cross or {}), fanout
        self.signals = {s: (v if isinstance(v, tuple) else (v, None)) for s, v in signals.items()}
        self.optional, self.implies, self.swappable, self.mux = (
            tuple(optional),
            tuple(implies),
            swappable,
            dict(mux or {}),
        )
        if (
            fanout not in ('point', 'bus', 'none')
            or not 1 <= len(self.roles) <= 2
            or set(self.optional) - set(self.signals)
        ):
            raise DesignError(f'Interface {name}: invalid fanout, roles or optional signals')

    def __call__(self, **pins: Any) -> Function:
        """The interface in its first role on these pads: I2C(sda=1, scl=2)."""
        return Function(self, self.roles[0], pins)

    def __getattr__(self, role: str) -> _Role:
        """The interface in a named role: SPI.peripheral(...), USB2.wire(...)."""
        if role.startswith('_') or role not in (*self.roles, WIRE):
            raise AttributeError(role)
        return _Role(self, role)

    def direction(self, role: str, signal: str) -> str:
        """Direction of a signal as that role sees it."""
        base = self.signals[signal][0]
        if role == WIRE:
            return PASSIVE
        return _FLIP.get(base, base) if len(self.roles) == 2 and role == self.roles[1] else base


class _Role:
    """Interface.role: callable like a function constructor; also names (interface, role) for pcbdc.pin_plan."""

    def __init__(self, interface: Interface, role: str) -> None:
        self.interface, self.role = interface, role

    def __call__(self, **pins: Any) -> Function:
        return Function(self.interface, self.role, pins)


class Function:
    """An interface in one role, on named pads of a part. Keyword arguments that are not signals are
    parameters (volts, i_ma, max_hz ...), recorded for reports."""

    def __init__(self, interface: Interface, role: str, pins: Mapping[str, Any]) -> None:
        self.interface, self.role = interface, role
        self.params = {k: v for k, v in pins.items() if k not in interface.signals}
        self.bits: dict[str, list[tuple[str, ...]]] = {}  # signal -> [pads of bit 0, pads of bit 1, ...]
        for signal, (_, width) in interface.signals.items():
            value = pins.get(signal)
            if value is None:
                if signal not in interface.optional:
                    raise DesignError(f'{interface.name}: signal {signal} needs a pad')
                continue
            pads = tuple(str(p) for p in (value if isinstance(value, (tuple, list)) else (value,)))
            if width is None:
                self.bits[signal] = [pads]
            elif len(pads) != width:
                raise DesignError(f'{interface.name}.{signal}: expected {width} pads')
            else:
                self.bits[signal] = [(p,) for p in pads]
        if not self.bits:
            raise DesignError(f'{interface.name}: a function needs at least one signal')

    def pads(self) -> list[str]:
        """Every pad of the function, in signal order."""
        return [p for bits in self.bits.values() for group in bits for p in group]

    def direction(self, signal: str) -> str:
        """Direction of a signal in this function's role."""
        return self.interface.direction(self.role, signal)


def Lines(direction: str, *, swappable: bool = False, **pins: str | int | Sequence[str | int]) -> Function:
    """Loose signals of one direction that need no mating: enables, sense inputs, a bank of inputs."""
    return Interface('lines', {name: direction for name in pins}, swappable=swappable)(**pins)


# Circuitry an interface implies (Interface(implies=...)); the check looks for it around every port.
class PullUp:
    """Each named signal has a resistor to a supply net, at most max_ohm."""

    def __init__(self, *signals: str, max_ohm: float) -> None:
        self.signals, self.max_ohm = signals, max_ohm


class Decouple:
    """A capacitor sits between this supply signal's net and a ground net (presence; distance is Board.decouple)."""

    def __init__(self, signal: str) -> None:
        self.signal = signal


class DiffPair:
    """The two signals are declared as a differential pair on the board (Board.diff_pair)."""

    def __init__(self, a: str, b: str) -> None:
        self.a, self.b = a, b


# ---- Part 2: the standard interfaces ----------------------------------------------------------------------------
# Table roles follow the usual MCU naming (tx/rx/sck/csn, sda/scl).
SPI = Interface(
    'spi',
    dict(sck=OUT, mosi=OUT, miso=IN, cs=OUT),
    roles=('controller', 'peripheral'),
    fanout='bus',
    optional=('miso', 'cs'),
    mux=dict(
        controller=('spi', dict(sck='sck', mosi='tx', miso='rx', cs='csn')),
        peripheral=('spi', dict(sck='sck', mosi='rx', miso='tx', cs='csn')),
    ),
)
I2C = Interface(
    'i2c',
    dict(sda=OD, scl=OD),
    fanout='bus',
    implies=(PullUp('sda', 'scl', max_ohm=10e3),),
    mux=dict(node=('i2c', dict(sda='sda', scl='scl'))),
)
UART = Interface(
    'uart',
    dict(tx=OUT, rx=IN),
    cross=dict(tx='rx', rx='tx'),
    fanout='point',
    optional=('tx', 'rx'),
    mux=dict(node=('uart', dict(tx='tx', rx='rx'))),
)
USB2 = Interface(
    'usb2', dict(dp=BIDIR, dm=BIDIR), roles=('host', 'device'), fanout='point', implies=(DiffPair('dp', 'dm'),)
)
SDIO = Interface(
    'sdio',
    dict(clk=OUT, cmd=BIDIR, dat=(BIDIR, 4)),
    roles=('host', 'card'),
    fanout='point',
    implies=(PullUp('cmd', 'dat', max_ohm=100e3),),
)
I2S = Interface(
    'i2s',
    dict(mclk=OUT, bclk=OUT, lrclk=OUT, dout=OUT, din=IN),
    roles=('controller', 'peripheral'),
    fanout='bus',
    optional=('mclk', 'dout', 'din'),
)
SWD = Interface('swd', dict(clk=OUT, dio=BIDIR), roles=('probe', 'target'), fanout='point')
ADC = Interface('adc', dict(ch=ANALOG), mux=dict(node=('adc', dict(ch=None))))
Supply = Interface('supply', dict(vdd=PWR, gnd=GND), optional=('gnd',), implies=(Decouple('vdd'),))
Ground = Interface('ground', dict(gnd=GND))


# ---- Part 3: parts on a board -----------------------------------------------------------------------------------
class PinMux(Protocol):
    """A part's pin-function table (`Part(mux=...)`): whether a pad can take one signal of a peripheral."""

    def allows(self, pad: str, kind: str, instance: int | None, role: str | None) -> bool: ...


class Part:
    """A package and the functions on its pads.

    pads: every pad name of the footprint. Each pad is claimed by exactly one function, or listed in nc
    (no internal connection), untyped (bound on the board, function not modelled yet) or mux_pads (pads
    whose function the board chooses, checked against `mux.allows(pad, kind, instance, role)`).
    kind: 'resistor', 'capacitor' ... for two-terminal parts the checker has to recognise.
    reviewed: where the pad map was checked against the manufacturer's data; None means not reviewed. A
    pcbdc.circuit Evidence gives its source when it has checked the whole pad map.
    device: the pcbdc.circuit device model of the part (which pad has which role); its pads are pads of the part.
    """

    def __init__(
        self,
        value: str,
        footprint: str,
        pads: Iterable[str | int],
        functions: Mapping[str, Function] | None = None,
        *,
        nc: Iterable[str | int] = (),
        untyped: Iterable[str | int] = (),
        mux: PinMux | None = None,
        mux_pads: Iterable[str | int] = (),
        kind: str | None = None,
        reviewed: str | Evidence | None = None,
        device: Device | None = None,
        **info: Any,
    ) -> None:
        self.value, self.footprint, self.kind, self.info = value, footprint, kind, info
        self.reviewed = reviewed.pad_review() if hasattr(reviewed, 'pad_review') else reviewed
        self.pads = tuple(str(p) for p in pads)
        self.functions = dict(functions or {})
        self.nc, self.untyped = tuple(map(str, nc)), tuple(map(str, untyped))
        self.mux, self.mux_pads = mux, tuple(map(str, mux_pads))
        claimed = defaultdict(list)
        for name, function in self.functions.items():
            for pad in function.pads():
                claimed[pad].append(name)
        for group, label in ((self.nc, 'nc'), (self.untyped, 'untyped'), (self.mux_pads, 'mux')):
            for pad in group:
                claimed[pad].append(label)
        unknown = sorted(set(claimed) - set(self.pads))
        double = sorted(p for p, owners in claimed.items() if len(owners) > 1)
        missing = [p for p in self.pads if p not in claimed]
        if unknown or double or missing:
            raise DesignError(
                f'Part {value}: unknown pads {unknown}, pads claimed twice {double}, unclaimed pads {missing}'
            )
        if self.mux_pads and mux is None:
            raise DesignError(f'Part {value}: mux_pads need a pin-function table')
        self.device = None if device is None else self._fits(device)

    def _fits(self, device):
        unknown = sorted(set(device.pads()) - set(self.pads))
        if unknown:
            raise DesignError(f'Part {self.value}: device pads {unknown} are not pads of the part')
        return device

    def with_device(self, device: Device) -> Self:
        """A copy of the part with this device model."""
        part = copy.copy(self)
        part.device = self._fits(device)
        return part

    def pin_map(self) -> dict[str, Pin]:
        """{pad: Pin} for the compiled design, each pad with the role its function gives it."""
        roles = {}
        for function in self.functions.values():
            for signal, bits in function.bits.items():
                for group in bits:
                    for pad in group:
                        roles[pad] = _IR_ROLE.get(function.direction(signal), 'passive')
        return {pad: Pin(pad, roles.get(pad, 'passive')) for pad in self.pads}


class Port:
    """One function of a placed part: flash.bus. kind and number say which peripheral a selectable pad uses."""

    def __init__(
        self, instance: Instance, name: str, function: Function, *, kind: str | None = None, number: int | None = None
    ) -> None:
        self.instance, self.name, self.function, self.kind, self.number = instance, name, function, kind, number

    @property
    def label(self) -> str:
        """'REF.NAME', the port's name in reports."""
        return f'{self.instance.ref}.{self.name}'

    def on(self, **nets: Net | None | Sequence[Net | None]) -> Self:
        """Bind signals to nets: one net per signal, or a sequence for a signal with a width."""
        binding = {}
        for signal, net in nets.items():
            bits = self.function.bits.get(signal)
            if bits is None:
                raise DesignError(f'{self.label}: no signal {signal}')
            values = list(net) if isinstance(net, (tuple, list)) else [net] * len(bits)
            if len(values) != len(bits):
                raise DesignError(f'{self.label}.{signal}: expected {len(bits)} nets')
            for group, value in zip(bits, values):
                binding.update({pad: value for pad in group})
        self.instance.pins(**binding)
        return self


class Instance:
    """A placed part: the component of the board plus its ports (instance.NAME is the port NAME)."""

    def __init__(self, registry: Registry, ref: str, part: Part, component: Component) -> None:
        self.registry, self.ref, self.part, self.component = registry, ref, part, component
        self.ports = {name: Port(self, name, function) for name, function in part.functions.items()}
        self.unused_ports: set[str] = set()

    def __getattr__(self, name: str) -> Port:
        ports = self.__dict__.get('ports', {})
        if name in ports:
            return ports[name]
        raise AttributeError(name)

    def pins(self, **bindings: Net | None) -> Self:
        """Bind pads to nets, pad by pad (None: an explicit no-connect)."""
        self.component.pins(**bindings)
        return self

    def use(self, name: str, function: Function, *, instance: int | None = None, via: str | None = None) -> Port:
        """Give multiplexed pads a function. instance: peripheral number in the pin table (SPI0 = 0).
        via: 'pio' or 'gpio' when the signals are driven from programmable I/O, which any pad can do."""
        pads = function.pads()
        taken = {p: port.name for port in self.ports.values() for p in port.function.pads()}
        bad = [p for p in pads if p not in self.part.mux_pads]
        clash = {p: taken[p] for p in pads if p in taken}
        if name in self.ports or bad or clash:
            raise DesignError(
                f'{self.ref}.{name}: duplicate port, pads without a selectable function {bad}, '
                f'or pads already in use {clash}'
            )
        kind = via
        if kind is None:
            spec = function.interface.mux.get(function.role)
            kind = spec[0] if spec else 'gpio'
        self.ports[name] = Port(self, name, function, kind=kind, number=instance)
        for signal, bits in function.bits.items():
            for group in bits:
                for pad in group:
                    self.component.pin_map[pad] = Pin(pad, _IR_ROLE.get(function.direction(signal), 'passive'))
        return self.ports[name]

    def unused(self, *names: str) -> Self:
        """Declare ports unused on this board: their pads must then stay unbound."""
        for name in names:
            if name not in self.ports:
                raise DesignError(f'{self.ref}: no port {name}')
            self.unused_ports.add(name)
        return self

    def swap_members(self, *names: str) -> tuple[str, tuple[int | str, ...]]:
        """(ref, pads) of interchangeable signals, in the form pin_swap_groups expects."""
        pads = []
        for name in names:
            function = self.ports[name].function
            if not function.interface.swappable:
                raise DesignError(f'{self.ref}.{name}: signals are not interchangeable')
            pads += function.pads()
        return self.ref, tuple(int(p) if p.isdigit() else p for p in pads)


class Registry:
    """Per-board function declarations. Created by Board.add; read by findings()."""

    def __init__(self, board: Board) -> None:
        self.board = board
        self.instances: dict[str, Instance] = {}
        self.links: list[Report] = []
        self.series: set[str] = set()

    def __getitem__(self, ref: str) -> Instance:
        return self.instances[ref]

    def add(self, part: Part, ref: str, component: Component) -> Instance:
        """Record a placed part; returns its Instance."""
        self.instances[ref] = instance = Instance(self, ref, part, component)
        return instance

    def link(self, name: str, ports: Sequence[Port], reason: str) -> None:
        """Record ports that belong together (Board.connect)."""
        if any(l['name'] == name for l in self.links) or len(ports) < 2:
            raise DesignError(f'connect {name}: needs a unique name and at least two ports')
        interface = ports[0].function.interface
        if any(p.function.interface is not interface for p in ports):
            raise DesignError(f'connect {name}: ports of different interfaces')
        if interface.fanout == 'none':
            raise DesignError(f'connect {name}: {interface.name} has nothing to mate')
        self.links.append(dict(name=name, ports=list(ports), reason=reason))

    def summary(self) -> Report:
        """Serializable record for the manifest and reports."""
        return dict(
            parts={
                ref: dict(
                    part=i.part.value,
                    reviewed=i.part.reviewed,
                    unused=sorted(i.unused_ports),
                    ports={
                        n: dict(
                            interface=p.function.interface.name,
                            role=p.function.role,
                            pads={s: [list(g) for g in bits] for s, bits in p.function.bits.items()},
                            **({'via': p.kind} if p.kind else {}),
                            **({'instance': p.number} if p.number is not None else {}),
                            **({'params': p.function.params} if p.function.params else {}),
                        )
                        for n, p in i.ports.items()
                    },
                )
                for ref, i in self.instances.items()
                if i.ports
            },
            links=[dict(name=l['name'], ports=[p.label for p in l['ports']], reason=l['reason']) for l in self.links],
            series=sorted(self.series),
        )


# ---- Part 4: the check ------------------------------------------------------------------------------------------
def findings(board: Board) -> list[Report]:
    """Rows {id, status, reason, evidence} for the requirements Board.add and Board.connect registered:
    'part:REF' per part with functions, 'function:NAME' per link, then 'function:single-driver' and
    'function:part-data-review' for the board."""
    registry = getattr(board, '_functions', None)
    if registry is None:
        return []
    return _rows(_Wiring(board, registry))


def _rows(wiring):
    registry = wiring.registry
    rows = [_part_row(wiring, i) for i in registry.instances.values() if i.ports or i.part.mux_pads]
    rows += [_link_row(wiring, link) for link in registry.links]
    rows.append(_single_driver_row(wiring))
    rows.append(_review_row(registry))
    return rows


# ---- Part 5: steps of the check ---------------------------------------------------------------------------------
class _Wiring:
    """The source netlist as the checks read it: the net on each pad, which nets a series part joins into
    one logical net, which nets are supplies and grounds, the push-pull outputs on each logical net and
    the two-terminal parts by kind."""

    def __init__(self, board, registry):
        self.board, self.registry = board, registry
        self._parent = {}  # union-find over net names
        for ref in registry.series:
            nets = [n.name for n in board.components[ref].connections.values() if n is not None]
            for other in nets[1:]:
                self._parent[self._find(nets[0])] = self._find(other)
        self.group = defaultdict(set)  # logical net -> {net names}
        self.members = defaultdict(set)  # net -> {(ref, pad)}
        for ref, component in board.components.items():
            for pad, net in component.connections.items():
                if net is not None:
                    self.members[net.name].add((ref, pad))
                    self.group[self._find(net.name)].add(net.name)
        self.supply, self.ground, self.drivers = set(), set(), defaultdict(list)
        for instance in registry.instances.values():
            for port in instance.ports.values():
                if port.name in instance.unused_ports:
                    continue
                for signal, bits in port.function.bits.items():
                    direction = port.function.direction(signal)
                    for pads in bits:
                        for pad in pads:
                            net = self.net_of(instance.ref, pad)
                            if net is None:
                                continue
                            if direction == PWR:
                                self.supply.add(net)
                            elif direction == GND:
                                self.ground.add(net)
                            elif direction == OUT:
                                self.drivers[self.logical(net)].append(f'{port.label}.{signal}')
        self.two_terminal = defaultdict(list)  # kind -> [(ref, value, net a, net b)]
        for instance in registry.instances.values():
            if instance.part.kind and len(instance.part.pads) == 2:
                a, b = (self.net_of(instance.ref, p) for p in instance.part.pads)
                if a and b:
                    self.two_terminal[instance.part.kind].append((instance.ref, instance.component.value, a, b))
        self.pairs = {frozenset((p['a'], p['b'])) for p in board.intent.get('diff_pairs', [])}

    def _find(self, x):
        parent = self._parent
        while parent.setdefault(x, x) != x:
            parent[x] = x = parent[parent[x]]
        return x

    def net_of(self, ref, pad):
        """Name of the net on a pad, or None."""
        net = self.board.components[ref].connections.get(pad)
        return net.name if net is not None else None

    def logical(self, net):
        """The logical net a net belongs to: nets joined through declared series parts share one."""
        return None if net is None else self._find(net)

    def port_nets(self, port, signal):
        """Logical net per bit, or None for an unbound bit."""
        return [self.logical(self.net_of(port.instance.ref, pads[0])) for pads in port.function.bits[signal]]


def _row(id, problems, passed, evidence):
    return dict(
        id=id,
        status='fail' if problems else 'pass',
        reason='; '.join(problems) if problems else passed,
        evidence=evidence,
    )


def _part_row(w, instance):
    """'part:REF': every function of one part is wired completely, on pads that can carry it, with the
    circuitry its interface implies."""
    problems, notes = [], []
    ref = instance.ref
    used = {p for port in instance.ports.values() for p in port.function.pads()}
    loose = [p for p in instance.part.mux_pads if p not in used and w.net_of(ref, p) is not None]
    if loose:
        problems.append(f'pads bound without a declared function: {loose}')
    wired_nc = [p for p in instance.part.nc if w.net_of(ref, p) is not None]
    if wired_nc:
        problems.append(f'no-connect pads bound to a net: {wired_nc}')
    for port in instance.ports.values():
        bound = [p for p in port.function.pads() if w.net_of(ref, p) is not None]
        if port.name in instance.unused_ports:
            if bound:
                problems.append(f'{port.name}: declared unused but pads {bound} are bound')
            continue
        if not bound:
            problems.append(f'{port.name}: not wired and not declared unused')
            continue
        problems += _signal_problems(w, port)
        problems += _capability_problems(port)
        _check_implied(w, port, problems, notes)
    return _row(
        'part:' + ref,
        problems,
        f'{len(instance.ports)} function(s) wired as declared',
        dict(part=instance.part.value, reviewed=instance.part.reviewed, problems=problems, notes=notes),
    )


def _signal_problems(w, port):
    """Each signal of a wired port: its pads on one net, required signals connected, and a signal that
    carries data reaching some other part."""
    problems = []
    ref, function, registry = port.instance.ref, port.function, w.registry
    for signal, bits in function.bits.items():
        direction = function.direction(signal)
        for index, pads in enumerate(bits):
            nets = {w.net_of(ref, p) for p in pads}
            tag = f'{port.name}.{signal}' + (f'[{index}]' if len(bits) > 1 else '')
            if len(nets) > 1:
                problems.append(
                    f'{tag}: pads {list(pads)} of one signal are on different nets {sorted(map(str, nets))}'
                )
                continue
            net = next(iter(nets))
            if net is None:
                if signal not in function.interface.optional:
                    problems.append(f'{tag}: required signal is not connected')
                continue
            if direction in (OUT, IN, BIDIR, OD):
                others = {
                    m
                    for n in w.group[w.logical(net)]
                    for m in w.members[n]
                    if m[0] != ref and m[0] not in registry.series
                }
                if not others:
                    problems.append(f'{tag}: net {net} reaches no other part')
    return problems


def _capability_problems(port):
    """Pads with a selectable function: the part's pin-function table allows this peripheral, number and role."""
    if port.kind in (None, 'gpio', 'pio'):
        return []
    problems = []
    function, mux = port.function, port.instance.part.mux
    roles = function.interface.mux.get(function.role, (None, {}))[1]
    for signal, bits in function.bits.items():
        for pads in bits:
            for pad in pads:
                if not mux.allows(pad, port.kind, port.number, roles.get(signal)):
                    problems.append(
                        f'{port.name}.{signal}: pad {pad} cannot be '
                        f'{port.kind}{"" if port.number is None else port.number} {roles.get(signal)}'
                    )
    return problems


def _check_implied(w, port, problems, notes):
    """The circuitry the port's interface implies; adds to problems, and to notes what was found."""
    for rule in port.function.interface.implies:
        if isinstance(rule, PullUp):
            _check_pull_ups(w, port, rule, problems, notes)
        elif isinstance(rule, Decouple):
            _check_decoupling(w, port, rule, problems, notes)
        elif isinstance(rule, DiffPair) and port.function.role != WIRE:
            a, b = w.port_nets(port, rule.a)[0], w.port_nets(port, rule.b)[0]
            if a and b and not any(frozenset((x, y)) in w.pairs for x in w.group[a] for y in w.group[b]):
                problems.append(f'{port.name}: {rule.a}/{rule.b} are not declared as a differential pair')


def _check_pull_ups(w, port, rule, problems, notes):
    function = port.function
    for signal in rule.signals:
        for index, net in enumerate(w.port_nets(port, signal) if signal in function.bits else []):
            if net is None:
                continue
            found = [
                (r, value)
                for r, value, a, b in w.two_terminal['resistor']
                if r not in w.registry.series
                for near, far in ((a, b), (b, a))
                if w.logical(near) == net and far in w.supply and (_parse_ohms(value) or float('inf')) <= rule.max_ohm
            ]
            if found:
                notes.append(f'{port.name}.{signal}: pull-up {found[0][0]} {found[0][1]}')
            else:
                problems.append(
                    f'{port.name}.{signal}{[index] if len(function.bits[signal]) > 1 else ""}: '
                    f'no pull-up of at most {rule.max_ohm:g} ohm to a supply'
                )


def _check_decoupling(w, port, rule, problems, notes):
    ref = port.instance.ref
    for net in {w.net_of(ref, p) for pads in port.function.bits.get(rule.signal, []) for p in pads} - {None}:
        caps = [
            r
            for r, _, a, b in w.two_terminal['capacitor']
            if (a == net and b in w.ground) or (b == net and a in w.ground)
        ]
        if caps:
            notes.append(f'{port.name}.{rule.signal}: {len(caps)} capacitor(s) on {net}')
        else:
            problems.append(f'{port.name}.{rule.signal}: no capacitor from {net} to ground')


def _mate(interface, a, b, signal):
    """Signal of port b that meets `signal` of port a."""
    if interface.cross and WIRE not in (a.function.role, b.function.role) and a.function.role == b.function.role:
        return interface.cross.get(signal, signal)
    return signal


def _link_row(w, link):
    """'function:NAME': the roles on a link fit its interface and the ports meet signal for signal."""
    ports, problems, met = link['ports'], [], []
    interface = ports[0].function.interface
    for port in ports:
        if port.name in port.instance.unused_ports:
            problems.append(f'{port.label} is declared unused')
    real = [p for p in ports if p.function.role != WIRE]
    count = {role: sum(1 for p in real if p.function.role == role) for role in interface.roles}
    if not real:
        problems.append('only pass-through ports: no device on this link')
    if len(interface.roles) == 2:
        if count[interface.roles[0]] > 1 or (interface.fanout == 'point' and count[interface.roles[1]] > 1):
            problems.append(f'roles do not fit a {interface.fanout} link: {count}')
        if len(real) > 1 and not count[interface.roles[0]]:
            problems.append(f'no {interface.roles[0]} on the link')
    elif interface.fanout == 'point' and len(real) > 2:
        problems.append(f'{len(real)} devices on a point-to-point link')
    first = next((p for p in real if p.function.role == interface.roles[0]), ports[0])
    for other in ports:
        if other is first:
            continue
        for signal in first.function.bits:
            partner = _mate(interface, first, other, signal)
            if partner not in other.function.bits:
                continue
            a, b = w.port_nets(first, signal), w.port_nets(other, partner)
            if a == b and None not in a:
                met.append(f'{first.label}.{signal} = {other.label}.{partner}')
                continue
            hint = next(
                (
                    f' (it meets {other.label}.{s})'
                    for s in other.function.bits
                    if s != partner and w.port_nets(other, s) == a and None not in a
                ),
                '',
            )
            problems.append(f'{first.label}.{signal} does not meet {other.label}.{partner}{hint}')
    return _row(
        'function:' + link['name'],
        problems,
        f'{interface.name}: {len(met)} signal connection(s) verified',
        dict(interface=interface.name, ports=[p.label for p in ports], met=met, problems=problems),
    )


def _single_driver_row(w):
    """'function:single-driver': no logical net carries two push-pull outputs."""
    clash = {net: pins for net, pins in w.drivers.items() if len(pins) > 1}
    return dict(
        id='function:single-driver',
        status='fail' if clash else 'pass',
        reason='; '.join(f'{net}: {", ".join(pins)}' for net, pins in sorted(clash.items()))
        or 'No net has two push-pull outputs',
        evidence=dict(nets={net: pins for net, pins in sorted(clash.items())}),
    )


def _review_row(registry):
    """'function:part-data-review': which part definitions have not been checked against manufacturer data."""
    unreviewed = sorted({i.part.value for i in registry.instances.values() if i.ports and i.part.reviewed is None})
    return dict(
        id='function:part-data-review',
        status='unverified' if unreviewed else 'pass',
        reason=(
            f'{len(unreviewed)} part definition(s) not reviewed against manufacturer data'
            if unreviewed
            else 'All part definitions reviewed'
        ),
        evidence=dict(unreviewed=unreviewed),
    )


def _parse_ohms(value):
    from pcbdc.annotations import parse_ohms  # imported on use: that module imports this one

    return parse_ohms(value)


# ---- Part 6: receipts -------------------------------------------------------------------------------------------
# What the check looked at, with the numbers. Per part and function: every signal's pad, direction and net,
# the pads it reaches (through series parts) and the support parts found on the way (series, pull-up,
# pull-down and decoupling values). A signal shared by two parts appears under both. Everything comes from
# the source netlist: no lengths, widths or other copper measurements exist before routing.
def collect(board: Board) -> Report:
    """The receipts of a board as plain data: summary, issues, links, parts (also written as JSON)."""
    registry = board.functions
    wiring = _Wiring(board, registry)
    rows = {r['id']: r for r in _rows(wiring)}
    tracer = _Tracer(wiring)
    parts = [
        tracer.part(instance, rows.get('part:' + ref, {}))
        for ref, instance in sorted(registry.instances.items())
        if instance.ports
    ]
    links = [_link_receipt(link, rows['function:' + link['name']]) for link in registry.links]
    typed = {ref for ref in registry.instances}
    raw = sorted(ref for ref in board.components if ref not in typed)
    issues = _issues(rows, parts, raw)
    count = lambda level: sum(1 for i in issues if i['level'] == level)
    return dict(
        board=board.name,
        scope='source netlist; not compiled, placed or routed by this report',
        summary=dict(
            parts_checked=len(parts),
            links_checked=len(links),
            components=len(board.components),
            checks=len(rows),
            passed=sum(1 for r in rows.values() if r['status'] == 'pass'),
            errors=count('error'),
            warnings=count('warning'),
            notes=count('note'),
        ),
        issues=issues,
        links=links,
        parts=parts,
        untyped_parts=raw,
    )


def markdown(data: Report) -> str:
    """The receipts as a Markdown report: summary, errors and warnings, links, then a pad table per part."""
    s = data['summary']
    out = [
        f'# Function receipts: {data["board"]}',
        '',
        f'Scope: {data["scope"]}.',
        '',
        '| Parts checked | Links checked | Checks | Passed | Errors | Warnings | Notes |',
        '|---|---|---|---|---|---|---|',
        f'| {s["parts_checked"]} of {s["components"]} | {s["links_checked"]} | {s["checks"]} | {s["passed"]} '
        f'| {s["errors"]} | {s["warnings"]} | {s["notes"]} |',
        '',
        '## Errors and warnings',
        '',
    ]
    out += _issue_lines(data['issues'])
    out += _link_lines(data['links'])
    out += ['', '## Parts']
    for part in data['parts']:
        out += _part_lines(part)
    out += ['', '## Parts outside these checks', '', ', '.join(data['untyped_parts']) or 'None.', '']
    return '\n'.join(out)


def write(board: Board, directory: str | Path) -> Report:
    """Write BOARD-receipts.json and BOARD-receipts.md into a directory; returns the data."""
    data = collect(board)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f'{board.name}-receipts.json').write_text(json.dumps(data, indent=1) + '\n')
    (directory / f'{board.name}-receipts.md').write_text(markdown(data))
    return data


def main(argv: Sequence[str] | None = None, prog: str = 'python -m pcbdc.functions') -> int:
    """python -m pcbdc.functions BOARD [-o DIRECTORY]: the receipts of a board of the active project. Prints
    them; with -o (relative to the project) writes BOARD-receipts.md and .json there instead and prints the
    summary. The status is 1 when the receipts hold errors. prog: the program name in the help."""
    import argparse

    from pcbdc.project import Project

    parser = argparse.ArgumentParser(
        prog=prog,
        description='Receipts for the function checks: what was checked, on which pads and nets, with the numbers.',
    )
    parser.add_argument('board')
    parser.add_argument(
        '-o', '--output', metavar='DIRECTORY', help='write BOARD-receipts.md and .json there (relative to the project)'
    )
    args = parser.parse_args(argv)
    project = Project.open()
    with project.activate():
        design = project.module(args.board).build()
        design.check()
        result = write(design, project.root / args.output) if args.output else collect(design)
    if args.output:
        print(json.dumps(result['summary']))
    else:
        print(markdown(result), end='')
    return 1 if result['summary']['errors'] else 0


# ---- Part 7: steps of the receipts ------------------------------------------------------------------------------
_FARAD = {'P': 1e-12, 'N': 1e-9, 'U': 1e-6, 'µ': 1e-6, 'M': 1e-3}


def parse_farads(value: object) -> float | None:
    """Farads of a capacitor value such as '100nF' or '4.7 uF'; None when the text is not one."""
    m = re.match(r'\s*(\d+(?:\.\d+)?)\s*([pnuµm])F', str(value), re.I)
    return float(m.group(1)) * _FARAD[m.group(2).upper() if m.group(2) != 'µ' else 'µ'] if m else None


def _eng(value, unit):
    for scale, prefix in ((1e6, 'M'), (1e3, 'k'), (1, ''), (1e-3, 'm'), (1e-6, 'u'), (1e-9, 'n'), (1e-12, 'p')):
        if abs(value) >= scale:
            return f'{value / scale:g} {prefix}{unit}'
    return f'0 {unit}'


def _short(net):
    """A net name without the prefix before its first colon."""
    return net.split(':', 1)[-1] if net else None


class _Tracer:
    """Builds the receipt of each part: what every signal is wired to and which support parts it passes."""

    def __init__(self, wiring):
        self.w, self.board, self.registry = wiring, wiring.board, wiring.registry
        registry = self.registry
        self.kinds = {
            ref: i.part.kind for ref, i in registry.instances.items() if i.part.kind and len(i.part.pads) == 2
        }
        self.label = {}  # (ref, pad) -> 'port.signal' or 'port.signal[bit]'
        for instance in registry.instances.values():
            for port in instance.ports.values():
                for signal, bits in port.function.bits.items():
                    for index, pads in enumerate(bits):
                        for pad in pads:
                            self.label[(instance.ref, pad)] = f'{port.name}.{signal}' + (
                                f'[{index}]' if len(bits) > 1 else ''
                            )

    def far(self, ref, pad):
        """Net on the other pad of a two-terminal part."""
        other = next(p for p in self.board.components[ref].pin_map if p != pad)
        return self.w.net_of(ref, other)

    def trace(self, ref, pads):
        """Pads reached from a pad through series parts, and the two-terminal parts met on the way."""
        w, board, registry = self.w, self.board, self.registry
        targets, support, seen, queue = [], [], set(), [(w.net_of(ref, pads[0]), [])]
        while queue:
            net, path = queue.pop(0)
            if net is None or net in seen:
                continue
            seen.add(net)
            for other, other_pad in sorted(w.members[net]):
                if other == ref and other_pad in pads:
                    continue
                kind, value = self.kinds.get(other), board.components[other].value
                if other in registry.series:
                    if self.far(other, other_pad) not in seen:
                        ohms = _parse_ohms(value)
                        support.append(
                            dict(kind='series', ref=other, value=value, **({'ohms': ohms} if ohms is not None else {}))
                        )
                        queue.append((self.far(other, other_pad), path + [other]))
                elif kind == 'resistor':
                    to = self.far(other, other_pad)
                    role = 'pull-up' if to in w.supply else 'pull-down' if to in w.ground else 'resistor'
                    support.append(dict(kind=role, ref=other, value=value, ohms=_parse_ohms(value), to=_short(to)))
                elif kind == 'capacitor':
                    to = self.far(other, other_pad)
                    support.append(
                        dict(kind='capacitor', ref=other, value=value, farads=parse_farads(value), to=_short(to))
                    )
                else:
                    targets.append(
                        dict(
                            ref=other,
                            pad=other_pad,
                            signal=self.label.get((other, other_pad)),
                            **({'via': path} if path else {}),
                        )
                    )
        return targets, support

    def signal(self, ref, name, pads, direction):
        """One signal (or one bit of a wide signal): its net, and either the decoupling and pad count of a
        supply or ground net, or what the signal reaches."""
        w, board = self.w, self.board
        nets = sorted({w.net_of(ref, p) for p in pads} - {None})
        entry = dict(
            signal=name, pads=list(pads), direction=direction, net=' / '.join(_short(n) for n in nets) if nets else None
        )
        if nets and (direction in (PWR, GND) or set(nets) & (w.supply | w.ground)):
            caps = [
                dict(ref=r, value=board.components[r].value, farads=parse_farads(board.components[r].value))
                for n in nets
                for r, p in sorted(w.members[n])
                if self.kinds.get(r) == 'capacitor' and self.far(r, p) in w.ground
            ]
            if direction == PWR:
                entry['decoupling'] = dict(
                    count=len(caps), total_farads=sum(c['farads'] or 0 for c in caps), capacitors=caps
                )
            entry['pads_on_net'] = sum(len(w.members[n]) for n in nets)
        elif nets:
            entry['targets'], entry['support'] = self.trace(ref, pads)
        return entry

    def function(self, instance, name, port):
        """One port of a part with all its signals."""
        function, signals = port.function, []
        for signal, bits in function.bits.items():
            direction = function.direction(signal)
            for index, pads in enumerate(bits):
                tag = signal + (f'[{index}]' if len(bits) > 1 else '')
                signals.append(self.signal(instance.ref, tag, pads, direction))
        return dict(
            name=name,
            interface=function.interface.name,
            role=function.role,
            unused=name in instance.unused_ports,
            signals=signals,
            **({'pin_function': f'{port.kind}{"" if port.number is None else port.number}'} if port.kind else {}),
            **({'params': function.params} if function.params else {}),
        )

    def part(self, instance, check):
        """One part: its check result, its functions and the connected pads that have no declared function."""
        ref, w = instance.ref, self.w
        functions = [self.function(instance, name, port) for name, port in instance.ports.items()]
        bound_untyped = [p for p in instance.part.untyped if w.net_of(ref, p)]
        return dict(
            ref=ref,
            part=instance.part.value,
            footprint=instance.component.footprint,
            reviewed=instance.part.reviewed,
            status=check.get('status', 'unchecked'),
            problems=check.get('evidence', {}).get('problems', []),
            functions=functions,
            untyped_pads=[dict(pad=p, net=_short(w.net_of(ref, p))) for p in bound_untyped],
        )


def _link_receipt(link, check):
    return dict(
        name=link['name'],
        interface=link['ports'][0].function.interface.name,
        reason=link['reason'],
        ports=[dict(port=p.label, role=p.function.role) for p in link['ports']],
        status=check['status'],
        verified=check['evidence']['met'],
        problems=check['evidence']['problems'],
    )


def _issues(rows, parts, raw):
    """Everything worth a reader's attention: failed checks as errors, unverified ones and unreviewed pad
    maps as warnings, pads and parts outside the checks as notes."""
    issues = []
    for row in rows.values():
        if row['status'] == 'fail':
            for problem in row['evidence'].get('problems') or [row['reason']]:
                issues.append(dict(level='error', check=row['id'], text=problem))
        elif row['status'] != 'pass' and row['id'] != 'function:part-data-review':
            issues.append(dict(level='warning', check=row['id'], text=row['reason']))
    unreviewed = defaultdict(list)
    for part in parts:
        if part['reviewed'] is None:
            unreviewed[part['part']].append(part['ref'])
    for value, refs in sorted(unreviewed.items()):
        issues.append(
            dict(
                level='warning',
                check='part-data',
                text=f'{value}: pad map not reviewed against manufacturer data ({", ".join(refs)})',
            )
        )
    for part in parts:
        if part['untyped_pads']:
            issues.append(
                dict(
                    level='note',
                    check='part:' + part['ref'],
                    text=f'{len(part["untyped_pads"])} connected pad(s) have no declared function',
                )
            )
    if raw:
        issues.append(
            dict(level='note', check='coverage', text=f'{len(raw)} part(s) declared pad by pad, outside these checks')
        )
    return issues


def _issue_lines(issues):
    if not issues:
        return ['None.']
    order = {'error': 0, 'warning': 1, 'note': 2}
    return ['| Level | Check | Finding |', '|---|---|---|'] + [
        f'| {"**ERROR**" if i["level"] == "error" else i["level"].upper()} | `{i["check"]}` | {i["text"]} |'
        for i in sorted(issues, key=lambda i: order[i['level']])
    ]


def _link_lines(links):
    out = ['', '## Links', '', '| Link | Interface | Result | Ports | Signals verified |', '|---|---|---|---|---|']
    for link in links:
        ports = ', '.join(f'{p["port"]} ({p["role"]})' for p in link['ports'])
        result = 'PASS' if link['status'] == 'pass' else '**FAIL**'
        out.append(f'| `{link["name"]}` | {link["interface"]} | {result} | {ports} | {len(link["verified"])} |')
    for link in links:
        out += ['', f'### {link["name"]}', '', link['reason'] or '', '']
        out += [f'- {line}' for line in link['verified']] + [f'- **ERROR** {line}' for line in link['problems']]
    return out


def _part_lines(part):
    result = 'PASS' if part['status'] == 'pass' else '**FAIL**'
    out = [
        '',
        f'### {part["ref"]}: {part["part"]} ({result})',
        '',
        f'Footprint `{part["footprint"]}`. Pad map reviewed: {part["reviewed"] or "no"}.',
        '',
    ]
    out += [f'- **ERROR** {p}' for p in part['problems']] + ([''] if part['problems'] else [])
    out += [
        '| Function | Signal | Pad | Direction | Net | Reaches | Support and numbers |',
        '|---|---|---|---|---|---|---|',
    ]
    for function in part['functions']:
        head = (
            f'{function["name"]} ({function["interface"]} {function["role"]}'
            + (f', {function["pin_function"]}' if function.get('pin_function') else '')
            + ')'
        )
        for signal in function['signals']:
            reach, notes = _reach_and_notes(function, signal)
            out.append(
                f'| {head} | {signal["signal"]} | {", ".join(signal["pads"])} | {signal["direction"]} '
                f'| {signal["net"] or "-"} | {reach} | {notes} |'
            )
    if part['untyped_pads']:
        out += [
            '',
            'Connected pads without a declared function: '
            + ', '.join(f'{p["pad"]} ({p["net"]})' for p in part['untyped_pads'])
            + '.',
        ]
    return out


def _reach_and_notes(function, signal):
    """The 'Reaches' and 'Support and numbers' cells of one signal row."""
    if function['unused']:
        return '', 'declared unused'
    if signal['net'] is None:
        return '', 'not connected'
    if 'targets' in signal:
        reach = (
            ', '.join(
                f'{t["ref"]}.{t["pad"]}' + (f' ({t["signal"]})' if t['signal'] else '') for t in signal['targets']
            )
            or 'nothing'
        )
        return reach, '; '.join(_support(x) for x in signal['support'])
    d = signal.get('decoupling')
    notes = (
        f'{d["count"]} capacitor(s) on the net, {_eng(d["total_farads"], "F")} total'
        if d and d['count']
        else 'no capacitor to ground'
        if d
        else ''
    )
    return f'{signal["pads_on_net"]} pads on the net', notes


def _support(item):
    if item['kind'] == 'series':
        return f'series {item["ref"]} {item["value"]}'
    if item['kind'] == 'capacitor':
        return f'{item["ref"]} {item["value"]} to {item["to"]}'
    return f'{item["kind"]} {item["ref"]} {item["value"]} to {item["to"]}'


if __name__ == '__main__':
    # Run through the importable module: the board's parts are instances of pcbdc.functions classes, which
    # the check must recognise, not of the copies this script would define as '__main__'.
    from pcbdc.functions import main as _main

    raise SystemExit(_main())
