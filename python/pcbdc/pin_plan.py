# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pin planning: which pad of a processor carries which signal, and which interchangeable pins trade places.

A board states once per processor signal what it needs (kind, peripheral role, direction), optionally
narrowed (`within=`), suggested (`prefer=`) or pinned (`fixed=`). `McuPins.assign()` picks a legal assignment
from the processor's pin-function table, binds the nets and creates the peripheral functions
(pcbdc.functions `Instance.use`) from that assignment.

    pins = board.mcu_pins(mcu, table='rp2350')                 # an McuPins
    pins.bus('flash', SPI.controller, sck=n['SCK'], mosi=n['MOSI'], miso=n['MISO'], cs=n['CS'])
    pins.lines('enable', OUT, en=n['EN'], fixed='12')
    pins.adc('sense', vbat=n['VBAT'])
    ports = pins.assign()                                      # {'flash': Port, 'enable': Port, 'sense': Port}

Once the parts are placed, `plan(data, pad_xy)` improves the assignment on the compiled design: every signal
moves to the legal pad nearest to the parts it connects to, and the nets of each swap group the board declared
(`placement_guidance(pin_swap_groups=...)`) are permuted among the group's pins. `apply(data, moves)` writes
the result into the design; the design must permit `pin_swaps`. The final assignment is written next to the
compiled design as pin-map.csv and pin-map.json (`write`); `Board.replay_pin_map(path)` feeds such a map back
in (`load`).

A pin-function table is a module `mcu/<name>.py` in the project's board definitions with HEADER_GPIO
{pad: gpio number}, allows(gpio, kind, instance, role), pwm_output(gpio) and optionally adc_channel(gpio),
gpio_name(gpio).

What assign() records for the planner, in placement_guidance.mcu_pin_functions[ref]:
{'table': name, 'signals': {net: [kind, label, role, extra]}}. label names the bus a signal belongs to (None
for independent lines); extra holds group, signal, within (pads), prefer, fixed, hold (a pad the planner must
keep, e.g. of a block) and instance (a required peripheral number). A board may also write this record
itself; extra may then be left out.

Parts
  1. Declaring pin needs: McuPins
  2. The assignment solver: solve
  3. Swaps on a placed design: plan, apply
  4. Steps of planning swaps
  5. The pin map: rows, write, load
"""

from __future__ import annotations

import csv
import hashlib
import io
import itertools
import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, Self, TypeAlias

from pcbdc.board import DesignError
from pcbdc.functions import ANALOG, IN, Function, Lines

if TYPE_CHECKING:
    from pcbdc.board import Board, NetRef, Point, Report
    from pcbdc.components import Integration
    from pcbdc.functions import Instance, Interface, Port, _Role

BIG = 1e9  # cost of an illegal pairing: any assignment that reaches it is rejected
MAX_INSTANCES = 8  # peripheral numbers tried per kind (SPI0 .. SPI7)
ORDER_MM = 2.0  # cost per squared rank step; above any length difference between neighbouring pins
SCHEMA = 'pcbdc.pin-map/1'
COLUMNS = ('module', 'signal', 'gpio', 'name', 'pad', 'kind', 'instance', 'role', 'group', 'origin', 'preferred')
LINE_KINDS = ('gpio', 'pio', 'pwm', 'adc')


class PinTable(Protocol):
    """A processor's pin-function table: a module mcu/<name>.py of the project, or an object with the same
    names (gpio_name and adc_channel are optional)."""

    HEADER_GPIO: Mapping[str | int, int]  # pad -> gpio number

    def allows(self, gpio: int, kind: str, instance: int | None, role: str | None) -> bool: ...

    def pwm_output(self, gpio: int) -> tuple[int, int | str]: ...


Pads: TypeAlias = Iterable[str | int]  # pads of the processor, by footprint pad number
PadChoice: TypeAlias = 'str | int | Mapping[str, str | int] | None'  # one pad, or {signal: pad}
SignalNets: TypeAlias = 'NetRef | Sequence[NetRef]'  # the net of a signal, or the nets of a wide one


def load_table(name: str) -> PinTable:
    """The pin-function table of that name: module mcu.<name> of the active project."""
    from pcbdc.project import Project

    return Project.open().module('mcu.' + name)


# ---- Part 1: declaring pin needs --------------------------------------------------------------------------------
class McuPins:
    """Signal needs on one MCU (a functions Instance or a component Integration with a main part).

    Group primitives: bus (all roles on one peripheral instance, one user per instance), lines (independent
    signals of one kind), block (n consecutive GPIOs moved as a unit). Call assign() once, after all
    declarations and before leave_open()/connect(); it returns the derived ports by group name."""

    def __init__(self, board: Board, target: Instance | Integration, table: str | PinTable) -> None:
        self.board = board
        self.inst = target._need_main() if hasattr(target, '_need_main') else target
        self.ref = self.inst.ref
        if isinstance(table, str):
            self.table_name, self.table = table, load_table(table)
        else:
            self.table_name, self.table = getattr(table, 'NAME', None) or table.__name__.rsplit('.', 1)[-1], table
        self.groups: list[Report] = []
        self.ports: dict[str, Port] | None = None  # set by assign()
        self.gpio = {str(p): g for p, g in self.table.HEADER_GPIO.items()}
        self.pad_of = {g: p for p, g in self.gpio.items()}

    # ---- declarations ---------------------------------------------------------------------------------------
    def bus(
        self,
        name: str,
        function: Interface | _Role,
        *,
        instance: int | None = None,
        within: Pads | Mapping[str, Pads] | None = None,
        prefer: PadChoice = None,
        fixed: PadChoice = None,
        **nets: SignalNets,
    ) -> Self:
        """All signals of one peripheral instance: bus('link', SPI.controller, sck=net, mosi=net, ...)."""
        interface, role = getattr(function, 'interface', function), getattr(function, 'role', None)
        role = role or interface.roles[0]
        spec = interface.mux.get(role)
        if spec is None:
            raise DesignError(f'{self.ref}.{name}: {interface.name} has no peripheral mux; use block() or lines()')
        kind, roles = spec
        unknown = set(nets) - set(interface.signals)
        if unknown:
            raise DesignError(f'{self.ref}.{name}: {interface.name} has no signals {sorted(unknown)}')
        return self._add(
            name,
            kind,
            {s: (n, roles.get(s)) for s, n in nets.items()},
            label=name,
            interface=(interface, role),
            within=within,
            prefer=prefer,
            fixed=fixed,
            instance=instance,
        )

    def lines(
        self,
        name: str,
        direction: str | None = None,
        *,
        kind: str = 'gpio',
        function: Interface | _Role | None = None,
        swappable: bool = False,
        within: Pads | Mapping[str, Pads] | None = None,
        prefer: PadChoice = None,
        fixed: PadChoice = None,
        **nets: SignalNets,
    ) -> Self:
        """Independent signals: kind 'gpio' (direction IN may use input-only pins), 'pio', 'pwm' or 'adc'.

        swappable=True: the signals are interchangeable among themselves (the contract says so; firmware reads
        the final order from the pin map). function=: a role-carrying interface without a peripheral mux
        (SWD.probe, bit-banged) on plain movable GPIOs; the contract keeps that function, direction is not needed."""
        if kind not in LINE_KINDS:
            raise DesignError(f'{self.ref}.{name}: lines kind must be one of {LINE_KINDS}')
        if function is not None:
            interface, role = getattr(function, 'interface', function), getattr(function, 'role', None)
            role = role or interface.roles[0]
            if kind != 'gpio' or swappable or interface.mux.get(role) is not None:
                raise DesignError(
                    f'{self.ref}.{name}: function= on lines() is for mux-less interfaces on plain gpio; '
                    'use bus() for peripherals; swappable= is for plain lines'
                )
            unknown = set(nets) - set(interface.signals)
            if unknown:
                raise DesignError(f'{self.ref}.{name}: {interface.name} has no signals {sorted(unknown)}')
            roles = {s: 'in' if interface.direction(role, s) == IN else None for s in nets}
            return self._add(
                name,
                'gpio',
                {s: (n, roles[s]) for s, n in nets.items()},
                interface=(interface, role),
                via='gpio',
                within=within,
                prefer=prefer,
                fixed=fixed,
                plain=True,
            )
        if direction is None:
            raise DesignError(f'{self.ref}.{name}: lines() needs a direction (or function=)')
        role = 'in' if kind == 'gpio' and direction == IN else None
        return self._add(
            name,
            kind,
            {s: (n, role) for s, n in nets.items()},
            via=direction,
            within=within,
            prefer=prefer,
            fixed=fixed,
            swappable=swappable,
        )

    def adc(
        self,
        name: str,
        *,
        within: Pads | Mapping[str, Pads] | None = None,
        prefer: PadChoice = None,
        fixed: PadChoice = None,
        **nets: SignalNets,
    ) -> Self:
        """Analog inputs: lines of kind 'adc'."""
        return self.lines(name, ANALOG, kind='adc', within=within, prefer=prefer, fixed=fixed, **nets)

    def block(
        self,
        name: str,
        function: Interface | _Role,
        *,
        via: str = 'pio',
        within: Pads | Mapping[str, Pads] | None = None,
        prefer: str | int | None = None,
        fixed: str | int | None = None,
        order: str = 'ascending',
        **nets: SignalNets,
    ) -> Self:
        """n consecutive GPIOs as a unit (PIO buses): signals in declaration order (bits of a wide signal in
        order) take start, start+1, ... ('descending': start, start-1, ...). prefer/fixed name the start pad.
        A block stays at that start: the planner does not move blocks."""
        if order not in ('ascending', 'descending'):
            raise DesignError(f'{self.ref}.{name}: order must be ascending or descending')
        if prefer is None and fixed is None:
            raise DesignError(
                f'{self.ref}.{name}: a block needs prefer= or fixed= (its start pad); '
                'moving blocks is not implemented yet'
            )
        interface, role = getattr(function, 'interface', function), getattr(function, 'role', None)
        role = role or interface.roles[0]
        start = self._pad(fixed if fixed is not None else prefer, name)
        return self._add(
            name,
            'pio' if via == 'pio' else 'gpio',
            {s: (n, None) for s, n in nets.items()},
            interface=(interface, role),
            via=via,
            within=within,
            prefer=None if fixed is not None else start,
            fixed=start if fixed is not None else None,
            block=order,
        )

    # ---- the assignment -------------------------------------------------------------------------------------
    def assign(self) -> dict[str, Port]:
        """Pick the assignment, bind nets, derive contracts, record the declaration. Returns {group: Port}."""
        if self.ports is not None:
            return self.ports
        replay = getattr(self.board, '_pin_map_replay', None)
        signals = self._signals(replay['modules'] if replay else None)
        component = self.inst.component
        taken = {p for port in self.inst.ports.values() for p in port.function.pads()}
        mux = set(self.inst.part.mux_pads)
        slots = [p for p in self.gpio if p in mux and p not in component.connections and p not in taken]
        nets = sorted(signals)
        if len(nets) > len(slots):
            raise DesignError(f'{self.ref}: {len(nets)} signals but only {len(slots)} free pads')
        tokens = [signals[n] for n in nets] + [None] * (len(slots) - len(nets))
        gpios = [self.gpio[p] for p in slots]

        def cost(i, j):
            prefer = tokens[i][3].get('prefer')
            return 0.0 if prefer == slots[j] else 1.0 + 1e-3 * j

        best = solve(self.table, gpios, slots, tokens, cost)
        if best is None:
            why = 'replayed pin map is illegal against the declarations' if replay else 'no legal assignment'
            raise DesignError(f'{self.ref}: {why} (table {self.table_name}); check fixed=, within= and instance=')
        _, order, instance = best
        pad_of = {nets[i]: slots[order[i]] for i in range(len(nets))}
        self.assignment = dict(pad_of)
        self.inst.pins(**{pad_of[n]: self.board.nets[n] for n in nets})
        self.ports = {}
        for g in self.groups:
            self.ports[g['name']] = self._derive_port(g, pad_of, instance)
        guidance = self.board.intent['placement_guidance'].setdefault('mcu_pin_functions', {})
        if self.ref in guidance:
            raise DesignError(
                f'{self.ref}: pin functions were already recorded by the older pins()/use() mechanism or a '
                'second mcu_pins(); declare every signal of one MCU with one mechanism'
            )
        guidance[self.ref] = dict(table=self.table_name, signals=signals)
        return self.ports

    def _derive_port(self, g, pad_of, instance):
        """The function of one declared group on the pads it was given (Instance.use)."""
        pads = {}
        for key, sig, bit, net, _ in g['flat']:
            pad = pad_of[self.board._net_name(net, g['name'])]
            if bit is None:
                pads[sig] = pad
            else:
                pads.setdefault(sig, []).append(pad)
        pads = {s: tuple(v) if isinstance(v, list) else v for s, v in pads.items()}
        if g['interface'] is not None:
            interface, role = g['interface']
            function = Function(interface, role, pads)
            number = instance.get((g['kind'], g['label'])) if g['label'] is not None else None
            via = g['via'] if g['block'] or g['plain'] else None
            return self.inst.use(g['name'], function, instance=number, via=via)
        function = Lines(g['via'], swappable=g['swappable'], **pads)
        return self.inst.use(g['name'], function, via=None if g['kind'] == 'gpio' else g['kind'])

    # ---- steps of declaring and assigning -------------------------------------------------------------------
    def _pad(self, value, what):
        pad = str(value)
        if pad not in self.gpio:
            raise DesignError(f'{self.ref}.{what}: {pad} is not a pad offered by table {self.table_name}')
        return pad

    def _per_signal(self, value, names, what):
        """prefer= or fixed= as {signal: pad}; a single pad is accepted for a group of one signal."""
        if value is None:
            return {}
        if not isinstance(value, dict):
            if len(names) != 1:
                raise DesignError(f'{self.ref}.{what}: give a dict {{signal: pad}} for a group of several signals')
            value = {names[0]: value}
        unknown = set(value) - set(names)
        if unknown:
            raise DesignError(f'{self.ref}.{what}: unknown signals {sorted(unknown)}')
        return {s: self._pad(p, what) for s, p in value.items()}

    def _add(
        self,
        name,
        kind,
        signals,
        *,
        label=None,
        interface=None,
        via=None,
        within=None,
        prefer=None,
        fixed=None,
        instance=None,
        block=None,
        swappable=False,
        plain=False,
    ):
        """Record one declared group. signals: {signal: (net or nets of a wide signal, table role)}."""
        if self.ports is not None:
            raise DesignError(f'{self.ref}: declare every signal before assign()')
        if any(g['name'] == name for g in self.groups) or name in self.inst.ports:
            raise DesignError(f'{self.ref}.{name}: duplicate group')
        flat = []  # (signal key, contract signal, bit index or None, net, table role)
        for sig, (net, role) in signals.items():
            if isinstance(net, (tuple, list)):
                flat += [(f'{sig}[{k}]', sig, k, n, role) for k, n in enumerate(net)]
            else:
                flat.append((sig, sig, None, net, role))
        keys = [f[0] for f in flat]
        if isinstance(within, dict):
            within = {s: {self._pad(p, name + '.within') for p in v} for s, v in within.items()}
        elif within is not None:
            within = {s: {self._pad(p, name + '.within') for p in within} for s in keys}
        self.groups.append(
            dict(
                name=name,
                kind=kind,
                label=label,
                interface=interface,
                via=via,
                flat=flat,
                within=within or {},
                prefer=self._per_signal(prefer, keys, name + '.prefer') if block is None else prefer,
                fixed=self._per_signal(fixed, keys, name + '.fixed') if block is None else fixed,
                instance=instance,
                block=block,
                swappable=swappable,
                plain=plain,
            )
        )
        return self

    def _signals(self, replay):
        """{net name: spec} with block positions resolved and replayed pins fixed."""
        out = {}
        for g in self.groups:
            pads = self._block_pads(g) if g['block'] else {}
            for key, _, _, net, role in g['flat']:
                name = self.board._net_name(net, f'{self.ref}.{g["name"]}.{key}')
                if name in out:
                    raise DesignError(f'{self.ref}: net {name} declared twice')
                extra = dict(group=g['name'], signal=key)
                if g['within'].get(key) is not None:
                    extra['within'] = sorted(g['within'][key])
                if g['block']:
                    extra['hold'] = pads[key]
                    extra['fixed' if g['fixed'] else 'prefer'] = pads[key]
                else:
                    for field in ('prefer', 'fixed'):
                        if key in g[field]:
                            extra[field] = g[field][key]
                if g['instance'] is not None:
                    extra['instance'] = g['instance']
                out[name] = [g['kind'], g['label'], role, extra]
        if replay is not None:
            self._fix_replayed(out, replay)
        return out

    def _block_pads(self, g):
        """{signal key: pad} of a block: consecutive GPIOs from its start pad."""
        pads = {}
        step = 1 if g['block'] == 'ascending' else -1
        g0 = self.gpio[g['fixed'] or g['prefer']]
        for k, f in enumerate(g['flat']):
            pad = self.pad_of.get(g0 + step * k)
            if pad is None or (g['within'].get(f[0]) is not None and pad not in g['within'][f[0]]):
                raise DesignError(
                    f'{self.ref}.{g["name"]}: block of {len(g["flat"])} does not fit from {g["fixed"] or g["prefer"]}'
                )
            pads[f[0]] = pad
        return pads

    def _fix_replayed(self, out, replay):
        """Pin every signal to the pad a replayed pin map gives it; the map must match the declarations."""
        rows = replay.get(self.ref)
        if not rows:
            raise DesignError(f'{self.ref}: replayed pin map has no rows for this module (stale map)')
        missing, extra = sorted(set(out) - set(rows)), sorted(set(rows) - set(out))
        if missing or extra:
            raise DesignError(
                f'{self.ref}: replayed pin map is stale: signals not in map {missing}, '
                f'signals no longer declared {extra}'
            )
        for net, row in rows.items():
            spec = out[net]
            if row['kind'] != spec[0] or (row.get('group') or None) != spec[3]['group']:
                raise DesignError(
                    f'{self.ref}: replayed pin map is stale for {net}: map says {row["kind"]}/'
                    f'{row.get("group")}, declaration says {spec[0]}/{spec[3]["group"]}'
                )
            spec[3]['fixed'] = str(row['pad'])
            spec[3].pop('hold', None)
            if spec[1] is not None and row.get('instance') not in (None, ''):
                spec[3]['instance'] = int(row['instance'])


# ---- Part 2: the assignment solver ------------------------------------------------------------------------------
def solve(
    table: PinTable,
    gpios: Sequence[int],
    pads: Sequence[str],
    signals: Sequence[list[Any] | None],
    cost: Callable[[int, int], float],
) -> tuple[float, list[int], dict[tuple[str, str], int]] | None:
    """Minimum-cost legal assignment of signals to slots.

    gpios/pads: one entry per slot. signals: one spec per token (None = free token); as many tokens as
    slots. cost(i, j): base cost of token i on slot j. Logical labels of one kind (two UART buses) take
    distinct peripheral instances; every label->instance mapping is tried. PWM signals land on distinct
    PWM outputs. Returns (total, assign, instance) or None when no legal assignment exists."""
    labels, pinned = {}, {}
    for spec in signals:
        if spec is not None and spec[1] is not None:
            labels.setdefault(spec[0], set()).add(spec[1])
            if _extra(spec).get('instance') is not None:
                pinned[(spec[0], spec[1])] = _extra(spec)['instance']
    kinds = sorted(labels)
    choices = [list(itertools.permutations(instances_of(table, gpios, k), len(labels[k]))) for k in kinds]
    best = None
    for combo in itertools.product(*choices):
        instance = {(k, l): i for k, perm in zip(kinds, combo) for l, i in zip(sorted(labels[k]), perm)}
        if any(instance[key] != number for key, number in pinned.items()):
            continue
        found = _solve_for_instances(table, gpios, pads, signals, cost, instance)
        if found is not None and (best is None or found[0] < best[0]):
            best = (*found, instance)
    return best


def _solve_for_instances(table, gpios, pads, signals, cost, instance):
    """(total, assign) of the cheapest assignment for one label->instance choice, or None. When two PWM
    signals land on one PWM output, that pairing is forbidden and the assignment is solved again."""
    forbidden = set()
    for _ in range(16):
        matrix = [
            [
                0.0
                if spec is None
                else BIG
                if (i, j) in forbidden or not legal(table, gpios[j], pads[j], spec, instance)
                else cost(i, j)
                for j in range(len(gpios))
            ]
            for i, spec in enumerate(signals)
        ]
        assign = _hungarian(matrix)
        total = sum(matrix[i][assign[i]] for i in range(len(gpios)))
        if total >= BIG:
            return None
        outputs, clash = {}, None
        for i, j in enumerate(assign):
            if signals[i] is not None and signals[i][0] == 'pwm':
                out = table.pwm_output(gpios[j])
                if out in outputs:
                    clash = (i, j)
                    break
                outputs[out] = i
        if clash is None:
            return total, assign
        forbidden.add(clash)
    return None


def legal(table: PinTable, gpio: int, pad: str, spec: Sequence[Any], instance: Mapping[tuple[str, str], int]) -> bool:
    """Whether pad/gpio can carry a signal spec given the label->instance choice."""
    kind, label, role = spec[:3]
    extra = _extra(spec)
    pin = extra.get('fixed') or extra.get('hold')
    if pin is not None and pad != pin:
        return False
    if extra.get('within') is not None and pad not in extra['within']:
        return False
    number = instance.get((kind, label)) if label is not None else extra.get('instance')
    return bool(table.allows(gpio, kind, number, role))


def instances_of(table: PinTable, gpios: Iterable[int], kind: str) -> list[int]:
    """Peripheral numbers of a kind that at least one of the GPIOs can serve."""
    return [i for i in range(MAX_INSTANCES) if any(table.allows(g, kind, i, None) for g in gpios)]


def _extra(spec):
    """The options of a signal spec [kind, label, role, extra]; {} when the spec has none."""
    return spec[3] if len(spec) > 3 and spec[3] else {}


def _hungarian(cost):
    """Minimum-cost perfect assignment for a square matrix; returns col per row."""
    n = len(cost)
    INF = float('inf')
    u, v, p, way = [0.0] * (n + 1), [0.0] * (n + 1), [0] * (n + 1), [0] * (n + 1)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        minv, used = [INF] * (n + 1), [False] * (n + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], INF, 0
            for j in range(1, n + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    result = [0] * n
    for j in range(1, n + 1):
        result[p[j] - 1] = j - 1
    return result


# ---- Part 3: swaps on a placed design ---------------------------------------------------------------------------
# A board declares swap groups in placement_guidance(pin_swap_groups=...):
# {name: {'members': [(reference, (pin, ...)), ...], 'note': str}}. Every listed pin is a slot. The nets on those
# slots (unconnected and ground-tied pins are free spares) may be permuted across all slots of the group. Each
# net then costs the Manhattan distance from its slot to the net's nearest pad outside the group, and an exact
# assignment minimizes the total. A processor declared with McuPins is planned the same way, restricted to
# the pads its pin-function table allows.
def plan(data: Report, pad_xy: Sequence[Point]) -> tuple[dict[int, int], list[Report]]:
    """Return (moves, report). moves maps destination pad -> source pad; pad_xy are mm.
    The report has one entry per processor and per swap group: what moved and the firmware pin map."""
    intent = json.loads(data.get('intent_json') or '{}')
    if not intent.get('permissions', {}).get('pin_swaps', False):
        raise ValueError('Design does not permit pin swaps')
    refs = {c['reference']: c for c in data['components']}
    names = [n['name'] for n in data['nets']]
    guidance = intent.get('placement_guidance', {})
    groups = guidance.get('pin_swap_groups', {})
    moves, report = {}, []
    group_slots = _group_slots(data, refs, groups)
    # Processors are planned in sequence; each sees the moves already planned for the ones before it.
    for reference, spec in sorted(guidance.get('mcu_pin_functions', {}).items()):
        c = refs[reference]
        mcu_slots = set(range(c['first_pad'], c['first_pad'] + c['pad_count']))
        if mcu_slots & group_slots:
            raise ValueError(f'{reference} is in both a swap group and an MCU function group')
        distance = _distance_to_other_parts(data, pad_xy, mcu_slots, moves)
        mcu_moves, mcu_report = _plan_mcu(data, pad_xy, reference, spec, names, distance)
        moves.update(mcu_moves)
        report.append(mcu_report)
    order = _bus_order(data, pad_xy, groups, refs, names)
    for group, spec in sorted(groups.items()):
        group_moves, group_report = _plan_group(data, pad_xy, group, spec, refs, names, order)
        moves.update(group_moves)
        report.append(group_report)
    return moves, report


def apply(data: Report, moves: Mapping[int, int]) -> Report:
    """Permute pad nets (dest <- source) and move relationship pads with their nets."""
    if not moves:
        return data
    old = {s: data['pads'][s]['net'] for s in moves.values()}
    if set(moves) != set(moves.values()):
        raise ValueError('Pin swap moves must be a permutation')
    for dest, src in moves.items():
        data['pads'][dest]['net'] = old[src]
    # A pin-specific (single-pad) relationship follows its net to the
    # destination pad, possibly on another component of the group; component-
    # level sides (several pads) stay on their component unchanged.
    follow = {src: dest for dest, src in moves.items()}
    for relationship in data['relationships']:
        for side in ('a', 'b'):
            pads = relationship[side]['pads']
            if len(pads) == 1 and pads[0] in follow:
                dest = follow[pads[0]]
                relationship[side]['pads'] = [dest]
                if relationship[side]['component'] >= 0:  # -1 = any component
                    relationship[side]['component'] = data['pads'][dest]['component']
    intent = json.loads(data.get('intent_json') or '{}')
    if intent.get('functions') and intent.get('placement_guidance', {}).get('mcu_pin_functions'):
        if refresh_contracts(intent, data, follow):
            data['intent_json'] = _canonical(intent)
    provenance = json.loads(data['provenance_json'])
    provenance['pin_swaps'] = sorted([dest, src] for dest, src in moves.items())
    data['provenance_json'] = _canonical(provenance)
    from pcbdc import circuit

    # The circuit declarations follow the moved signals, then the rows are evaluated again on the swapped pads
    # (they read the provenance set above).
    if circuit.spec.declared(intent):
        # Only pins the board declared interchangeable (swap groups, processor pin functions) carry their signal's
        # declarations along; any other moved pad keeps its roles, so a swap that breaks a part is still found.
        guidance = intent.get('placement_guidance', {})
        refs = {c['reference']: c for c in data['components']}
        equivalent = _group_slots(data, refs, guidance.get('pin_swap_groups', {}))
        for reference in guidance.get('mcu_pin_functions', {}):
            c = refs[reference]
            equivalent |= set(range(c['first_pad'], c['first_pad'] + c['pad_count']))
        followed = circuit.follow_swaps(
            intent, data, {src: dest for src, dest in follow.items() if src in equivalent and dest in equivalent}
        )
        if circuit.refresh(intent, data) or followed:
            data['intent_json'] = _canonical(intent)
    data['semantic_hash'] = ''
    data['semantic_hash'] = hashlib.sha256(_canonical(data).encode()).hexdigest()
    return data


def declared_groups(data: Report) -> Report:
    """Everything plan() would plan: the declared swap groups, and 'mcu:REF' for each processor."""
    intent = json.loads(data.get('intent_json') or '{}')
    guidance = intent.get('placement_guidance', {})
    return {
        **guidance.get('pin_swap_groups', {}),
        **{f'mcu:{ref}': spec for ref, spec in guidance.get('mcu_pin_functions', {}).items()},
    }


# ---- Part 4: steps of planning swaps ----------------------------------------------------------------------------
def _group_slots(data, refs, groups):
    """Pad indices of every pin listed in a swap group."""
    slots = set()
    for group, spec in sorted(groups.items()):
        for reference, pins in spec['members']:
            c = refs[reference]
            slots |= {
                i
                for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])
                if data['pads'][i]['number'] in {str(p) for p in pins}
            }
    return slots


def _distance_to_other_parts(data, pad_xy, mcu_slots, moves):
    """distance(net, slot): Manhattan distance from a pad of one processor to the net's nearest pad on any
    other component. Nets already moved by an earlier processor's plan are seen at their new pads, so a net
    shared by two processors pulls toward the other one's planned pin."""
    anchors = {}
    for i, pad in enumerate(data['pads']):
        net = data['pads'][moves[i]]['net'] if i in moves else pad['net']
        if net >= 0 and i not in mcu_slots:
            anchors.setdefault(net, []).append(pad_xy[i])

    def nearest_anchor(net, slot):
        if not anchors.get(net):
            return 0.0
        x, y = pad_xy[slot]
        return min(abs(x - ax) + abs(y - ay) for ax, ay in anchors[net])

    return nearest_anchor


def _plan_mcu(data, pad_xy, reference, spec, names, anchors_for):
    """Function-constrained assignment of an MCU's GPIO slots.

    spec = {'table': pin-function table name, 'signals': {net: [kind, label, role(, extra)]}}; extra adds
    within/fixed/hold/prefer/instance. Logical labels of one kind (e.g. two UARTs) map to distinct physical
    instances; every label-to-instance mapping is tried. PWM signals must land on distinct PWM outputs.
    Undeclared and held (fixed/hold) nets on GPIO pads stay where they are.
    """
    table = load_table(spec['table'])
    c = next(x for x in data['components'] if x['reference'] == reference)
    pads = {data['pads'][i]['number']: i for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])}
    # Held signals (fixed, replayed, blocks) are not slots: like undeclared nets they stay where they are
    # and take no part in the costs.
    signals = {
        net: tuple(req)
        for net, req in spec['signals'].items()
        if not (_extra(req).get('fixed') or _extra(req).get('hold'))
    }
    header = {str(n): g for n, g in table.HEADER_GPIO.items()}
    slots = [
        pads[n]
        for n in header
        if n in pads and (data['pads'][pads[n]]['net'] < 0 or names[data['pads'][pads[n]]['net']] in signals)
    ]
    gpio = {pads[n]: g for n, g in header.items() if n in pads}
    tokens = [data['pads'][s]['net'] for s in slots]
    specs = [signals[names[t]] if t >= 0 else None for t in tokens]
    numbers = [data['pads'][s]['number'] for s in slots]

    def cost(i, j):
        # Only distance counts. prefer= is not a cost here: it gave the net the slot it sits on now, and a
        # nearer legal pad always wins.
        return anchors_for(tokens[i], slots[j])

    best = solve(table, [gpio[s] for s in slots], numbers, specs, cost)
    if best is None:
        raise ValueError(f'No legal function assignment for {reference}')
    total, assign, instance = best
    before = sum(anchors_for(t, s) for t, s in zip(tokens, slots) if t >= 0)
    after = sum(anchors_for(tokens[i], slots[j]) for i, j in enumerate(assign) if tokens[i] >= 0)
    moves, rows = {}, []
    for i, j in enumerate(assign):
        if i != j:
            moves[slots[j]] = slots[i]
        if tokens[i] >= 0:
            kind, label, role = specs[i][:3]
            number = instance.get((kind, label)) if label is not None else _extra(specs[i]).get('instance')
            rows.append(
                dict(
                    net=names[tokens[i]],
                    gpio=gpio[slots[j]],
                    pin=data['pads'][slots[j]]['number'],
                    was_gpio=gpio[slots[i]],
                    function=kind,
                    instance=number,
                    role=role,
                )
            )
    return moves, dict(
        group=f'mcu:{reference}',
        note=f'{spec["table"]} function-constrained',
        slots=len(slots),
        cost_mm_before=round(before, 3),
        cost_mm_after=round(after, 3),
        instances={f'{k}:{l}': i for (k, l), i in instance.items()},
        firmware_map=sorted(rows, key=lambda r: r['gpio']),
        moved=[r for r in rows if r['gpio'] != r['was_gpio']],
    )


def _plan_group(data, pad_xy, group, spec, refs, names, order):
    """(moves, report entry) of one declared swap group: shortest total distance without crossings."""
    slots = []
    for reference, pins in spec['members']:
        c = refs[reference]
        numbers = {data['pads'][i]['number']: i for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])}
        slots += [numbers[str(pin)] for pin in pins]
    slot_set = set(slots)
    free = lambda net: net < 0 or names[net].endswith('GND')
    tokens = [data['pads'][s]['net'] for s in slots]
    anchors = {}
    for i, pad in enumerate(data['pads']):
        if pad['net'] >= 0 and i not in slot_set:
            anchors.setdefault(pad['net'], []).append(pad_xy[i])

    def cost(net, slot):
        if free(net) or net not in anchors:
            return 0.0
        x, y = pad_xy[slot]
        return min(abs(x - ax) + abs(y - ay) for ax, ay in anchors[net])

    def crossing(net, slot):
        # Planar order first: a convex cost on the rank difference makes the optimal
        # assignment order-preserving (no two nets of the bus cross); length breaks ties.
        if net not in order['net'] or slot not in order['slot']:
            return 0.0
        return ORDER_MM * (order['net'][net] - order['slot'][slot]) ** 2

    length = [[cost(t, s) for s in slots] for t in tokens]
    matrix = [[length[i][j] + crossing(t, s) for j, s in enumerate(slots)] for i, t in enumerate(tokens)]
    assign = _hungarian(matrix)
    before = sum(length[i][i] for i in range(len(slots)))
    after = sum(length[i][assign[i]] for i in range(len(slots)))
    ranked = lambda slot_of: [
        (order['slot'][slot_of(i)], order['net'][t])
        for i, t in enumerate(tokens)
        if t in order['net'] and slot_of(i) in order['slot']
    ]
    crossings = dict(
        before=_inversions(ranked(lambda i: slots[i])), after=_inversions(ranked(lambda i: slots[assign[i]]))
    )
    moves, rows = {}, []
    for i, j in enumerate(assign):
        if i != j and not (free(tokens[i]) and free(data['pads'][slots[j]]['net'])):
            moves[slots[j]] = slots[i]
            if not free(tokens[i]):
                pa, pb = data['pads'][slots[i]], data['pads'][slots[j]]
                rows.append(
                    dict(
                        net=names[tokens[i]],
                        from_pin=f'{data["components"][pa["component"]]["reference"]}.{pa["number"]}',
                        to_pin=f'{data["components"][pb["component"]]["reference"]}.{pb["number"]}',
                    )
                )
        elif i != j:
            moves[slots[j]] = slots[i]
    return moves, dict(
        group=group,
        note=spec.get('note', ''),
        slots=len(slots),
        cost_mm_before=round(before, 3),
        cost_mm_after=round(after, 3),
        bus_crossings=crossings,
        moved=rows,
    )


def _inversions(pairs):
    """Number of pairs out of order: how many nets of a bus cross on the way to their slots."""
    pairs = sorted(pairs)
    return sum(1 for i in range(len(pairs)) for j in range(i + 1, len(pairs)) if pairs[j][1] < pairs[i][1])


def _bus_order(data, pad_xy, groups, refs, names):
    """Ranks for crossing-free assignment of a bus between one package and one connector.

    For each package that carries swap slots, find the component most of the slot nets go to
    (the bus partner). Slots are ranked by their angle around the package centre, measured from
    the direction of the partner and cut on the far side (the perimeter is unrolled as seen from
    the partner). Nets are ranked by the sideways position of their partner pad. Equal ranks mean
    the net leaves the package on the side it has to arrive on. Ranks are shared by all groups of
    a package so groups do not cross each other either. Packages without a clear partner (under
    60 % of the nets) get no ranks and keep the length-only assignment."""
    by_part = {}
    for spec in groups.values():
        for reference, pins in spec['members']:
            c = refs[reference]
            numbers = {data['pads'][i]['number']: i for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])}
            by_part.setdefault(reference, []).extend(numbers[str(pin)] for pin in pins)
    slot_rank, net_rank = {}, {}
    for reference, slots in by_part.items():
        c = refs[reference]
        own = range(c['first_pad'], c['first_pad'] + c['pad_count'])
        cx = sum(pad_xy[i][0] for i in own) / len(own)
        cy = sum(pad_xy[i][1] for i in own) / len(own)
        nets = {data['pads'][s]['net'] for s in slots}
        nets = {n for n in nets if n >= 0 and not names[n].endswith('GND')}
        targets = {}
        for i, pad in enumerate(data['pads']):
            if pad['net'] in nets and i not in own:
                targets.setdefault(pad['component'], {}).setdefault(pad['net'], []).append(pad_xy[i])
        if not targets:
            continue
        partner, reached = max(targets.items(), key=lambda item: len(item[1]))
        if len(reached) < max(3, 0.6 * len(nets)):
            continue
        points = [min(v, key=lambda q: (q[0] - cx) ** 2 + (q[1] - cy) ** 2) for v in reached.values()]
        dx = sum(q[0] for q in points) / len(points) - cx
        dy = sum(q[1] for q in points) / len(points) - cy
        norm = math.hypot(dx, dy) or 1.0
        dx, dy = dx / norm, dy / norm

        def angle(slot):
            x, y = pad_xy[slot][0] - cx, pad_xy[slot][1] - cy
            return math.atan2(dx * y - dy * x, dx * x + dy * y)  # 0 toward the partner, +-pi on the far side

        def sideways(net):
            q = min(reached[net], key=lambda q: (q[0] - cx) ** 2 + (q[1] - cy) ** 2)
            return dx * (q[1] - cy) - dy * (q[0] - cx)

        ordered_slots = sorted(set(slots), key=angle)
        ordered_nets = sorted(reached, key=sideways)
        scale = (len(ordered_slots) - 1) / max(1, len(ordered_nets) - 1)
        slot_rank.update({s: float(k) for k, s in enumerate(ordered_slots)})
        net_rank.update({n: k * scale for k, n in enumerate(ordered_nets)})
    return dict(slot=slot_rank, net=net_rank)


def refresh_contracts(
    intent: Report, data: Report, follow: Mapping[int, int], tables: Callable[[str], PinTable] | None = None
) -> bool:
    """After a pin swap (follow: source pad index -> destination pad index), move each MCU port's pads to
    where its nets went and re-derive bus instances from the final pads, so the recorded use() contracts
    match the swapped design. Returns True when something changed."""
    mcu = intent.get('placement_guidance', {}).get('mcu_pin_functions', {})
    parts = (intent.get('functions') or {}).get('parts', {})
    names = [n['name'] for n in data['nets']]
    changed = False
    for ref, spec in sorted(mcu.items()):
        if ref not in parts:
            continue
        c = next(x for x in data['components'] if x['reference'] == ref)
        index = {data['pads'][i]['number']: i for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])}
        table = None
        for name, port in sorted(parts[ref]['ports'].items()):
            pads = {
                s: [
                    [data['pads'][follow.get(index[p], index[p])]['number'] if p in index else p for p in group]
                    for group in bits
                ]
                for s, bits in port['pads'].items()
            }
            if pads == port['pads']:
                continue
            port['pads'], changed = pads, True
            if port.get('instance') is None:
                continue
            table = table or (tables or load_table)(spec['table'])
            header = {str(p): g for p, g in table.HEADER_GPIO.items()}
            common = None
            for bits in pads.values():
                for group in bits:
                    for pad in group:
                        net = data['pads'][index[pad]]['net']
                        role = spec['signals'].get(names[net], [None] * 3)[2] if net >= 0 else None
                        found = {i for i in range(MAX_INSTANCES) if table.allows(header[pad], port.get('via'), i, role)}
                        common = found if common is None else common & found
            if not common:
                raise ValueError(f'{ref}.{name}: swapped pads fit no single {port.get("via")} instance')
            port['instance'] = min(common)
    return changed


def _canonical(data):
    from pcbdc.project import canonical

    return canonical(data)


# ---- Part 5: the pin map ----------------------------------------------------------------------------------------
def rows(data: Report, tables: Callable[[str], PinTable] = load_table) -> list[Report]:
    """Pin-map rows of a compiled (possibly pin-swapped) design: one row per declared MCU signal."""
    intent = json.loads(data.get('intent_json') or '{}')
    names = [n['name'] for n in data['nets']]
    out = []
    for ref, spec in sorted(intent.get('placement_guidance', {}).get('mcu_pin_functions', {}).items()):
        table = tables(spec['table'])
        header = {str(p): g for p, g in table.HEADER_GPIO.items()}
        c = next(x for x in data['components'] if x['reference'] == ref)
        found = {}
        for i in range(c['first_pad'], c['first_pad'] + c['pad_count']):
            pad = data['pads'][i]
            net = names[pad['net']] if pad['net'] >= 0 else None
            if net in spec['signals'] and pad['number'] in header:
                found[net] = pad['number']
        missing = sorted(set(spec['signals']) - set(found))
        if missing:
            raise ValueError(f'{ref}: declared signals not on any offered pad: {missing}')
        groups = {}
        for net, s in spec['signals'].items():
            key = (_extra(s).get('group') or (s[0], s[1])) if s[1] is not None else None
            if key is not None:
                groups.setdefault(key, []).append((header[found[net]], s[2]))
        for net, s in spec['signals'].items():
            extra, pad, gpio = _extra(s), found[net], header[found[net]]
            key = (extra.get('group') or (s[0], s[1])) if s[1] is not None else None
            number, role = _instance_and_role(table, gpio, s, groups.get(key, [(gpio, s[2])]))
            preferred = extra.get('prefer')
            origin = 'fixed' if extra.get('fixed') == pad else 'preferred' if preferred == pad else 'planned'
            name = table.gpio_name(gpio) if hasattr(table, 'gpio_name') else f'GPIO{gpio}'
            out.append(
                dict(
                    module=ref,
                    signal=net,
                    gpio=gpio,
                    name=name,
                    pad=pad,
                    kind=s[0],
                    instance=number,
                    role=role,
                    group=extra.get('group') or s[1],
                    origin=origin,
                    preferred=preferred if preferred and preferred != pad else None,
                )
            )
    return sorted(out, key=lambda r: (r['module'], r['gpio'], r['signal']))


def _instance_and_role(table, gpio, spec, group_gpios):
    """(peripheral number, role) a pin-map row shows for one signal on its final GPIO. group_gpios:
    (gpio, role) of every signal of the same bus, which together decide the bus's peripheral number."""
    kind, label, role = spec[:3]
    if kind == 'pwm' and hasattr(table, 'pwm_output'):
        out = table.pwm_output(gpio)
        return out[0], 'ab'[out[1]] if isinstance(out[1], int) and out[1] in (0, 1) else out[1]
    if kind == 'adc' and hasattr(table, 'adc_channel'):
        return table.adc_channel(gpio), None
    if kind in ('gpio', 'pio'):
        return None, role
    fixed = _extra(spec).get('instance')
    if fixed is not None:
        return fixed, role
    common = None
    for g, r in group_gpios:
        found = {i for i in range(MAX_INSTANCES) if table.allows(g, kind, i, r)}
        common = found if common is None else common & found
    if not common or len(common) == MAX_INSTANCES:
        return None, role
    return min(common), role


def to_csv(table_rows: Iterable[Mapping[str, Any]]) -> str:
    """The rows as CSV text with the COLUMNS header."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator='\n')
    writer.writerow(COLUMNS)
    for r in table_rows:
        writer.writerow(['' if r[c] is None else r[c] for c in COLUMNS])
    return buffer.getvalue()


def document(
    table_rows: Iterable[Mapping[str, Any]],
    *,
    board: str | None = None,
    seed: int | None = None,
    toolchain: Report | None = None,
    sources: Mapping[str, str] | None = None,
    semantic_hash: str | None = None,
) -> Report:
    """The rows as the pin-map.json document, with the identity of the design they belong to."""
    return dict(
        schema=SCHEMA,
        board=board,
        seed=seed,
        toolchain=toolchain,
        sources=sources,
        design_semantic_hash=semantic_hash,
        columns=list(COLUMNS),
        pins=[{c: r[c] for c in COLUMNS} for r in table_rows],
    )


def write(
    directory: str | Path,
    data: Report,
    *,
    board: str | None = None,
    seed: int | None = None,
    toolchain: Report | None = None,
    tables: Callable[[str], PinTable] = load_table,
) -> list[Report]:
    """Write pin-map.csv and pin-map.json for a compiled design; returns the rows ([] writes nothing)."""
    table_rows = rows(data, tables)
    if not table_rows:
        return table_rows
    sources = json.loads(data.get('provenance_json') or '{}').get('sources') or {}
    picked = {k: v for k, v in sources.items() if board and Path(k).stem == board} or None
    directory = Path(directory)
    (directory / 'pin-map.csv').write_text(to_csv(table_rows), encoding='utf-8')
    doc = document(
        table_rows, board=board, seed=seed, toolchain=toolchain, sources=picked, semantic_hash=data.get('semantic_hash')
    )
    (directory / 'pin-map.json').write_text(json.dumps(doc, indent=2, sort_keys=False) + '\n', encoding='utf-8')
    return table_rows


def load(path: str | Path) -> Report:
    """Read a pin-map.json for replay: {'path', 'sha256', 'modules': {ref: {signal: row}}}."""
    path = Path(path)
    raw = path.read_bytes()
    doc = json.loads(raw)
    if doc.get('schema') != SCHEMA:
        raise DesignError(f'{path}: not a {SCHEMA} pin map')
    modules = {}
    for row in doc['pins']:
        modules.setdefault(row['module'], {})[row['signal']] = row
    return dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest(), modules=modules)
