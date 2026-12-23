# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Operating modes: the conditions of one state of the circuit (rail voltages, driven and released ports, switch
states) and what must hold in it, checked on the DC solution of solve.py.

    m = board.circuit.mode('reset', reason='processor in reset: EN_N released')     # in a component: c.circuit.mode
    m.rail(n['3V3'], 3.3, tol=0.05).rail(n['GND'], 0).release('U1.en_n')            # the conditions
    m.expect.level(n['LOAD_EN'], below='vil', of='U2.en')         # one row: circuit:mode:reset:level:LOAD_EN
    m.expect.on('Q1')                                             # the solved state of a transistor, at every corner
    m.expect.enabled('U3')                                        # its en pad at or above its on threshold
    m.expect.resistance(n['ILIM'], min_ohm=9e3, max_ohm=11e3)     # what a programming pin sees, switches as solved

Any scope that offers ref, pin, net, rail and declare can host modes: a board, a component, a system. Each
expectation is one declaration under intent['circuit_modes'], {id, expect, params, source, mode: the conditions},
and one row; evaluate(graph, items) gives the rows from that form on any Graph, a board's or a joined one. A row
fails outside its bound at some solved corner, and is unverified where a limit the computation needs is not stated.

Parts
  1. Declaring a mode: mode, Mode (rail, drive, release, state, condition, assume)
  2. What must hold in it: m.expect (levels, margins, currents, resistances, states, edge times, check points);
     reading
  3. The check behind each expectation: thresholds, level, margin, contention, current, resistance, on and off
  4. Readings as a condition varies: check points and crossings
  5. Edge times: settles, rise, fall; preconditions
  6. Rows and report sections: evaluate, `points`, `modes`
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, TypeAlias

from pcbdc.board import DesignError
from pcbdc.circuit.contracts import bounded, is_kind, missing, row
from pcbdc.circuit.graph import settle, si
from pcbdc.circuit.solve import _STATES, label, port, solve, supplies
from pcbdc.circuit.spec import KINDS, evaluator, extension, report_section
from pcbdc.circuit.spec import scope as options_scope
from pcbdc.project import authored_at

if TYPE_CHECKING:
    from typing import Self

    from pcbdc.board import NetRef, PinRef, Report, RequirementClass
    from pcbdc.circuit.graph import Graph
    from pcbdc.circuit.spec import Spec
    from pcbdc.circuit.system import System

Scope: TypeAlias = 'Spec | System'  # where a mode is declared: a board's Spec, a component's Local, a system
Options: TypeAlias = 'str | Iterable[str] | None'  # the build options a declaration is asked in (None: every one)

# ---- Part 1: declaring a mode ----


@extension('mode')
def mode(scope: Scope, name: str, *, reason: str = '', options: Options = None) -> Mode:
    """Declare an operating mode in a scope (a board's Spec, a component's Local, a system): returns its Mode.
    options: the build options its expectations are asked in (default: every option)."""
    return Mode(scope, name, reason, options)


class Mode:
    """m.rail, m.drive, m.release, m.state and m.assume state the conditions (each returns the mode); m.expect.*
    declares what must hold and returns the row id circuit:mode:<mode>:<expectation>:<subject>. Conditions may
    follow the expectations: declarations hold them by reference until the intent is serialised."""

    def __init__(self, scope: Scope, name: object, reason: str = '', options: Options = None) -> None:
        self._scope, self.options = scope, options
        self.data = dict(name=str(name), reason=reason, rails={}, ports={}, states={}, assumptions=[])

    @property
    def expect(self) -> _Expect:
        return _Expect(self)

    def rail(self, net: NetRef, volts: float, tol: float = 0.0) -> Self:
        """The net is an ideal source of `volts`, within the relative tolerance `tol` (0.05: five per cent). A pin
        REF.ROLE or REF.PAD in place of a net states the level of that pad's node in this mode only: a supply the part
        makes itself, on a pad left without a net (a module's own 3V3 output), which its ports' supply= refers to."""
        try:
            net = self._scope.net(net)
        except DesignError:
            if '.' not in str(getattr(net, 'name', net)):
                raise
            net = self._scope.pin(net)
        else:
            self._scope.rail(net, 'supply' if volts else 'ground')
        self.data['rails'][net] = [volts, tol]
        return self

    def capacitance(self, net: NetRef, farads: float) -> Self:
        """Capacitance on a net besides what its parts state (traces, a cable, a probe), for edge times."""
        self.data.setdefault('capacitance', {})[self._scope.net(net)] = farads
        return self

    def drive(self, pin: PinRef, level: str) -> Self:
        """A push-pull, tristate or open-drain port in a stated state: high or 'low'."""
        if level not in ('high', 'low'):
            raise DesignError(f"Mode {self.data['name']}: a pin is driven 'high' or 'low', not {level!r}")
        self.data['ports'][self._scope.pin(pin)] = level
        return self

    def release(self, pin: PinRef) -> Self:
        """A port in high impedance: leakage up to its leak_ua, and its internal pull."""
        self.data['ports'][self._scope.pin(pin)] = 'released'
        return self

    def state(self, ref: str, state: str) -> Self:
        """A switch, or a transistor whose state is given rather than solved: open, closed, on or off."""
        if state not in _STATES:
            raise DesignError(f'Mode {self.data["name"]}: a state is one of {", ".join(_STATES)}, not {state!r}')
        self.data['states'][self._scope.ref(ref)] = _STATES[state]
        return self

    def condition(self, **conditions: float) -> Self:
        """Operating conditions of this mode, by name (temperature_c=45, light_lux=200, ...; the vocabulary is open):
        part behaviours (devices.py) are evaluated there. Unstated ones take their nominal (temperature_c 25)."""
        self.data.setdefault('conditions', {}).update(conditions)
        return self

    def assume(self, kind: str, text: str) -> Self:
        """A precondition hardware cannot show (kind: firmware, sequencing, ...). All of a mode are one row,
        circuit:mode:<mode>:preconditions, class Unknown and unverified; in a component the instance follows
        (circuit:mode:<mode>:preconditions:<instance>), as the subject of every other expectation carries it."""
        if not self.data['assumptions']:
            instance = getattr(self._scope, 'instance', None)
            self._declare('preconditions', instance, {}, None, 'unknown', 'preconditions hardware cannot show')
        self.data['assumptions'].append([kind, text])
        return self

    def _declare(self, expect, subject, params, id, cls, reason, options=None):
        name = self.data['name']
        scope = options_scope(self.options if options is None else options)
        words = ' '.join(
            f'{key} {value["name"] if isinstance(value, dict) else value}'
            for key, value in params.items()
            if value is not None and value != subject and key not in ('reads', 'at', 'within', 'span')
        )
        said = ' '.join(filter(None, (subject, expect, words)))
        text = f'Mode {name}: {said}' + (f': {reason}' if reason else '') + scope.text
        return self._scope.declare(
            KEY,
            id or scope.id(':'.join(filter(None, ('circuit:mode', name, expect.replace('_', '-'), subject)))),
            cls,
            text,
            expect=expect,
            params=params,
            mode=self.data,
            source=authored_at(),
            **scope.item,
        )


# ---- Part 2: what must hold in a mode ----


class _Expect:
    """m.expect: what must hold in the mode. Every method takes id=, cls= (default hard), reason= and options= (the
    build options it is asked in; default: those of the mode)."""

    def __init__(self, mode: Mode) -> None:
        self._mode, self._scope = mode, mode._scope

    def level(
        self,
        node: NetRef,
        *,
        above: float | str | None = None,
        below: float | str | None = None,
        of: PinRef | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The voltage of a net at every corner: at least `above`, at most `below`; each volts, or 'vih' / 'vil'
        of the port `of`, or the name of one of its thresholds (port(..., thresholds=)) at its unfavourable end."""
        named = [b for b in (above, below) if isinstance(b, str)]
        if (above is None and below is None) or (named and of is None):
            raise DesignError(
                "expect.level needs above= or below=: volts, or 'vih', 'vil' or a threshold name with of='REF.PORT'"
            )
        node = self._scope.net(node)
        return self._mode._declare(
            'level',
            node,
            dict(node=node, above=above, below=below, of=of and self._scope.pin(of)),
            id,
            cls,
            reason,
            options,
        )

    def margin(
        self,
        pin: PinRef,
        *,
        low: float | None = None,
        high: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The receiver sees a valid level with margin: `low` volts below its VIL or `high` volts above its VIH
        (one given: that level; both: either)."""
        if low is None and high is None:
            raise DesignError('expect.margin needs low= or high=, in volts')
        pin = self._scope.pin(pin)
        return self._mode._declare('margin', pin, dict(pin=pin, low=low, high=high), id, cls, reason, options)

    def contention(
        self,
        net: NetRef,
        *,
        max_ma: float,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """No driver that reaches the net sources or sinks more than `max_ma` (or its own i_max) against a driver
        of the opposite level."""
        net = self._scope.net(net)
        return self._mode._declare('contention', net, dict(net=net, max_ma=max_ma), id, cls, reason, options)

    def enabled(
        self,
        ref: str,
        *,
        on: bool = True,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The en pad of a supply or charger at every corner: at or above its on threshold (on=True; the en port's
        vih, enable_on_v of its model), or at or below its off threshold (on=False; vil, enable_off_v)."""
        ref = self._scope.ref(ref)
        pin = self._scope.pin(f'{ref}.en')
        return self._mode._declare(
            'enabled' if on else 'disabled', ref, dict(pin=pin, on=bool(on)), id, cls, reason, options
        )

    def current(
        self,
        ref: str,
        *,
        max_ma: float | None = None,
        min_ma: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The magnitude of the current through a part (a transistor: drain or collector) at every corner."""
        if max_ma is None and min_ma is None:
            raise DesignError('expect.current needs max_ma= or min_ma=')
        ref = self._scope.ref(ref)
        return self._mode._declare(
            'current', ref, dict(ref=ref, max_ma=max_ma, min_ma=min_ma), id, cls, reason, options
        )

    def resistance(
        self,
        node: NetRef,
        *,
        min_ohm: float | None = None,
        max_ohm: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The resistance a net sees at every corner, with every rail, source and leakage of the mode at zero and
        each switch in its solved state (a conducting MOSFET as its rds_on): what a resistor-programmed pin is set
        by when a transistor switches part of its network."""
        if min_ohm is None and max_ohm is None:
            raise DesignError('expect.resistance needs min_ohm= or max_ohm=')
        node = self._scope.net(node)
        return self._mode._declare(
            'resistance', node, dict(node=node, min_ohm=min_ohm, max_ohm=max_ohm), id, cls, reason, options
        )

    def settles(
        self,
        node: NetRef,
        *,
        within_s: float,
        to: float | str,
        after: Mode,
        of: PinRef | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """After the change from the mode `after` (a Mode of the same scope: a drive or a state that differs) to this
        one, the net crosses `to` within `within_s` seconds: vih (rising) or 'vil' (falling) of the port `of`, or
        volts. A first-order RC estimate: the resistance the net sees in this mode times its capacitance."""
        if not isinstance(after, Mode) or after._scope is not self._scope:
            raise DesignError('expect.settles needs after=: the Mode before the change, declared in the same scope')
        return self._edge('settles', node, within_s, to, of, None, after.data, id, cls, reason, options)

    def rise(
        self,
        node: NetRef,
        *,
        within_s: float,
        to: float | str,
        of: PinRef | None = None,
        start: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The net rises from `start` volts (default: the lowest rail of the mode) above `to` within `within_s`
        seconds; `to` as for settles. A first-order RC estimate on this mode's network."""
        return self._edge('rise', node, within_s, to, of, start, None, id, cls, reason, options)

    def fall(
        self,
        node: NetRef,
        *,
        within_s: float,
        to: float | str,
        of: PinRef | None = None,
        start: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The net falls from `start` volts (default: the highest rail of the mode) below `to` within `within_s`
        seconds; `to` as for settles. A first-order RC estimate on this mode's network."""
        return self._edge('fall', node, within_s, to, of, start, None, id, cls, reason, options)

    def _edge(self, expect, node, within_s, to, of, start, after, id, cls, reason, options):
        if (isinstance(to, str) and (to not in ('vih', 'vil') or of is None)) or not within_s > 0:
            raise DesignError(
                f"expect.{expect} needs within_s= (seconds) and to=: volts, or 'vih' or 'vil' with of='REF.PORT'"
            )
        node = self._scope.net(node)
        return self._mode._declare(
            expect,
            node,
            dict(node=node, within_s=within_s, to=to, of=of and self._scope.pin(of), start=start, after=after),
            id,
            cls,
            reason,
            options,
        )

    def on(
        self,
        ref: str,
        *,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The transistor or switch conducts at every corner."""
        ref = self._scope.ref(ref)
        return self._mode._declare('on', ref, dict(ref=ref), id, cls, reason, options)

    def off(
        self,
        ref: str,
        *,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The transistor or switch blocks at every corner."""
        ref = self._scope.ref(ref)
        return self._mode._declare('off', ref, dict(ref=ref), id, cls, reason, options)

    def ratings(
        self,
        ref: str,
        *,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """The transistor's gate-source and drain-source voltages stay within its vgs_max and vds_max (magnitudes,
        either polarity) at every corner."""
        ref = self._scope.ref(ref)
        return self._mode._declare('ratings', ref, dict(ref=ref), id, cls, reason, options)

    def points(
        self,
        name: str,
        *,
        reads: Report,
        vary: str,
        at: Mapping[float, str],
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """A truth table: at each value of the condition `vary`, at={value: band expected}, the reading `reads` lies in
        that band at every tolerance corner, against the whole tolerance of each threshold. One row
        circuit:mode:<mode>:points:<name>; its table gives per point the value, the band read and the margin."""
        if set(at.values()) - set(reads['bands']):
            raise DesignError(f'expect.points {name}: bands expected must be among {", ".join(reads["bands"])}')
        return self._reading(
            'points', name, reads, vary, dict(at=[[x, band] for x, band in at.items()]), id, cls, reason, options
        )

    def crossings(
        self,
        name: str,
        *,
        reads: Report,
        vary: str,
        within: Mapping[str, tuple[float, float]],
        span: tuple[float, float] | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
        options: Options = None,
    ) -> str:
        """Where the reading crosses its thresholds as the condition `vary` sweeps `span` (temperature_c: -40..125):
        within={threshold: (low, high)}, the values of `vary` between which it crosses at every tolerance corner. The
        net has to change monotonically with the condition. One row circuit:mode:<mode>:crossings:<name>."""
        span = span or SPANS.get(vary)
        named = {t for bounds in reads['bands'].values() for t in bounds if t is not None}
        if (
            span is None
            or not span[0] < span[1]
            or set(within) - named
            or any(len(w) != 2 or w[0] > w[1] for w in within.values())
        ):
            raise DesignError(
                f'expect.crossings {name}: within={{threshold of the reading: (low, high)}} and span=(low, high) of {vary}'
            )
        return self._reading(
            'crossings',
            name,
            reads,
            vary,
            dict(within=[[t, *w] for t, w in within.items()], span=list(span)),
            id,
            cls,
            reason,
            options,
        )

    def _reading(self, expect, name, reads, vary, more, id, cls, reason, options):
        s = self._scope
        reads = dict(
            reads,
            node=s.net(reads['node']),
            of=reads['of'] and s.pin(reads['of']),
            ratio_of=reads['ratio_of'] and s.net(reads['ratio_of']),
        )
        return self._mode._declare(expect, name, dict(reads=reads, vary=vary, **more), id, cls, reason, options)


def reading(
    node: NetRef,
    *,
    of: PinRef | None = None,
    ratio_of: NetRef | None = None,
    **bands: tuple[float | str | None, float | str | None],
) -> Report:
    """How a named outcome is read from a net, for expect.points and expect.crossings: bands {name: (lower, upper)},
    each bound the name of a threshold of the port `of` (port(..., thresholds=): a share of its supply), or a number:
    a share of the net `ratio_of`, else volts; None leaves the band open on that side."""
    bounds = [t for band in bands.values() for t in band]
    if (
        not bands
        or any(len(band) != 2 for band in bands.values())
        or (any(isinstance(t, str) for t in bounds) and of is None)
    ):
        raise DesignError('reading needs bands name=(lower, upper), with of= where a bound names a threshold of a port')
    return dict(node=node, of=of, ratio_of=ratio_of, bands={name: list(band) for name, band in bands.items()})


# ---- Part 3: the check behind each expectation ----

KEY = 'circuit_modes'
_SWITCHED = ('nmos', 'pmos', 'npn', 'pnp', 'switch', 'ic')
SPANS = {'temperature_c': (-40.0, 125.0)}  # the span a condition is swept over unless a crossing states one
TOLERANCE = 1e-4  # of the span: how closely crossings are found


def _n(value, scale=1.0):
    return f'{value * scale:.3f}'.rstrip('0').rstrip('.')


def _span(values, unit, scale=1.0):
    return f'{_n(min(values), scale)}..{_n(max(values), scale)} {unit}' if values else 'not solved'


def _three(value):
    """(min, typ, max) of a number, (min, max) or (min, typ, max)."""
    if not isinstance(value, (list, tuple)):
        return value, value, value
    return (value[0], (value[0] + value[1]) / 2, value[1]) if len(value) == 2 else tuple(value)


def _threshold(graph, found, pin, name, end=1):
    """A port's vih or vil per solved corner, in volts: a number, or 'RATIO*vdd' of its supply in that corner; any
    other name is one of its thresholds (shares of its supply), at `end` (0 min, 1 typ, 2 max). None when it cannot
    be had; the reason is then among the gaps. The limit and its claim join the solution's."""
    check, index = port(graph, pin)
    part = graph.device(check['ref'])[0]
    if index is None:
        found['problems'].append(
            check
            if check['status'] != 'pass'
            else dict(check, status='fail', reason=f'{pin} is not a port of the device model of {part}')
        )
        return None
    element, prop = graph.elements[index], name if name in ('vih', 'vil') else 'thresholds'
    stated = element.value.get(name) if prop == name else (element.value.get('thresholds') or {}).get(name)
    raw, supply = (
        stated if prop == name or stated is None else f'{_three(stated)[end]}*vdd',
        supplies(graph, element)[0],
    )
    ratio = float(raw.lower().removesuffix('vdd').rstrip(' *')) if isinstance(raw, str) else None
    if raw is None:
        found['gaps'].append(
            dict(
                parts=[part],
                ref=part,
                reason=(
                    f"{pin}: {name} is not stated: state {name}= (volts, or a share of the supply as '0.7*vdd') in port(...) of the device model of {part}"
                    if prop == name
                    else f"{pin}: threshold {name} is not stated: state thresholds={{'{name}': share of its supply}} in port(...) of "
                    f'the device model of {part}'
                ),
            )
        )
        return None
    found['limits'].append(dict(ref=part, property=name, of=pin, value=raw))
    found['claims'].append(graph.claim(part, 'electrical', [prop]))
    if ratio is not None and any(supply not in sample['volts'] for sample in found['samples']):
        found['gaps'].append(
            dict(
                parts=[part],
                reason=f'{pin}: {name} {raw} needs the voltage of its supply port: name it with '
                f'supply= in port(...) and state the rail of that net in the mode',
            )
        )
        return None
    return [raw if ratio is None else ratio * sample['volts'][supply] for sample in found['samples']]


def _settle(check, found, failures=()):
    """The checks of one expectation. fail: a solved corner breaks the bound, or a node it rests on floats.
    unverified: a corner has no solution, a limit is missing or part data it rests on is not verified. The
    check carries what was solved; the failing terminals of the mode's pins follow it."""
    floats = [
        f'{node} floats{why}: nothing but leakage holds it, no resistive path to a rail or a driver'
        for node, why in found['floating'].items()
    ]
    gaps = found['gaps'] + [
        c
        for c in {(c['ref'], c['claim'], c['reason']): c for c in found['claims']}.values()
        if c['status'] != 'verified'
    ]
    check = dict(
        check,
        limits=found['limits'],
        solved=dict(
            corners=found['corners'],
            volts={node: [round(v, 6) for v in span] for node, span in sorted(found['nodes'].items())},
            milliamps={name: [round(a * 1e3, 6) for a in span] for name, span in found['currents'].items()},
            states=found['states'],
            ports={name: p['state'] for name, p in found['ports'].items()},
        ),
    )
    if floats or failures:
        check.update(status='fail', reason='; '.join((*floats, *failures)))
    elif gaps:
        check.update(status='unverified', reason='; '.join(dict.fromkeys(g['reason'] for g in gaps)), unverified=gaps)
    else:
        check['status'] = 'pass'
    return [check, *found['problems']]


def _level(graph, mode, p):
    node = p['node']
    found = solve(graph, mode, [node])
    volts = [sample['volts'].get(node) for sample in found['samples']]
    failures = []
    for word, bound, sign in (('above', p['above'], 1), ('below', p['below'], -1)):
        limits = _threshold(graph, found, p['of'], bound, 1 + sign) if isinstance(bound, str) else [bound] * len(volts)
        short = [
            (sign * (v - limit), v, limit)
            for v, limit in zip(volts, limits or ())
            if bound is not None and v is not None
        ]
        if short and min(short)[0] < 0:
            _, v, limit = min(short)
            failures.append(
                f'{node} is {_n(v)} V at worst, not {word} '
                + (f'{bound.upper()} {_n(limit)} V of {p["of"]}' if isinstance(bound, str) else f'{_n(limit)} V')
            )
    solved = [v for v in volts if v is not None]
    return _settle(
        dict(what='level', node=node, value=_span(solved, 'V'), note=f'{node} is {_span(solved, "V")}'), found, failures
    )


def _enabled(graph, mode, p):
    """enabled / disabled: the level of the en pad's node against its vih (on) or vil (off)."""
    end = graph.pin(p['pin'])
    if 'node' not in end or end['status'] == 'fail':
        return [end]
    bound = 'vih' if p['on'] else 'vil'
    checks = _level(
        graph,
        mode,
        dict(node=end['node'], above=bound if p['on'] else None, below=None if p['on'] else bound, of=p['pin']),
    )
    return [dict(checks[0], what='enabled' if p['on'] else 'disabled', pin=p['pin']), *checks[1:]]


def _margin(graph, mode, p):
    pin = graph.pin(p['pin'])
    if 'node' not in pin or pin['status'] == 'fail':
        return [pin]
    node = pin['node']
    found = solve(graph, mode, [node])
    volts = [sample['volts'].get(node) for sample in found['samples']]
    sides = [
        (word, name, need, sign, _threshold(graph, found, p['pin'], name))
        for word, name, need, sign in (('low', 'vil', p['low'], -1), ('high', 'vih', p['high'], 1))
        if need is not None
    ]
    solved = [k for k, v in enumerate(volts) if v is not None]  # the corners in which the node is held
    margins = {
        word: {k: sign * (volts[k] - limits[k]) for k in solved}
        for word, _, _, sign, limits in sides
        if limits is not None
    }
    failures = []
    if len(margins) == len(sides):
        short = [k for k in solved if not any(margins[word][k] >= need for word, _, need, _, _ in sides)]
        if short:
            k = max(short, key=lambda k: min(need - margins[word][k] for word, _, need, _, _ in sides))
            failures.append(
                f'{node} is {_n(volts[k])} V at worst at {p["pin"]}: '
                + ', '.join(
                    f'{_n(margins[word][k])} V {"below" if word == "low" else "above"} {name.upper()} {_n(limits[k])} V, needs {need} V'
                    for word, name, need, _, limits in sides
                )
            )
    worst = {word: round(min(margin.values()), 6) for word, margin in margins.items() if margin}
    solved = [v for v in volts if v is not None]
    return _settle(
        dict(
            what='margin',
            pin=p['pin'],
            node=node,
            margins=worst,
            value=_span(solved, 'V'),
            note=f'{p["pin"]} sees {_span(solved, "V")}; margin '
            + ', '.join(f'{word} {_n(m)} V' for word, m in worst.items()),
        ),
        found,
        failures,
    )


def _contention(graph, mode, p):
    """Solved with every driver as strong as its limits allow (i_short); a driver that states only voh and vol
    is taken at its weakest, so the current is then a lower bound: it fails above the limit, and within it the
    row is unverified until the driver states i_short."""
    found = solve(graph, mode, [p['net']], strong=True)
    drivers = {name: port for name, port in found['ports'].items() if port['state'] != 'released'}
    peak = {name: max(abs(a) for a in found['currents'][name]) for name in drivers if name in found['currents']}
    worst = [
        max(abs(sample['currents'][name]) for name in drivers) for sample in found['samples'] if drivers
    ]  # per corner
    opposed = len({port['state'] for port in drivers.values()}) == 2
    weak = [name for name, port in drivers.items() if port.get('bound') != 'strongest'] if opposed else []
    least = ' at least' if weak else ''
    said = ' and '.join(f'{name} ({port["state"]})' for name, port in drivers.items())
    receivers = {
        name: found['nodes'].get(port['node']) for name, port in found['ports'].items() if port['state'] == 'released'
    }
    seen = (
        '; meanwhile ' + ', '.join(f'{name} sees {_span(span, "V")}' for name, span in receivers.items() if span)
        if any(receivers.values())
        else ''
    )
    failures = []
    if opposed and worst and max(worst) * 1e3 > p['max_ma']:
        failures.append(
            f'{p["net"]} carries contention: {said} drive against each other with{least} up to {_n(max(worst), 1e3)} mA, '
            f'limit {p["max_ma"]} mA{seen}'
        )
    for name, amps in peak.items():
        i_max = drivers[name]['i_max']
        if i_max is not None:
            part = graph.device(name.rpartition('.')[0])[0]
            found['limits'].append(dict(ref=part, property='i_max', of=name, value=i_max))
            found['claims'].append(graph.claim(part, 'electrical', ['i_max']))
            if amps > i_max:
                failures.append(
                    f'{p["net"]} loads {name} with{least} up to {_n(amps, 1e3)} mA, its i_max is {_n(i_max, 1e3)} mA'
                )
    for name in weak if worst else ():
        part = graph.device(name.rpartition('.')[0])[0]
        found['gaps'].append(
            dict(
                parts=[part],
                ref=part,
                reason=(
                    f'{name}: the contention current on {p["net"]} is a lower bound ({_n(max(worst), 1e3)} mA with {name} at its weakest, from '
                    f'{"voh" if drivers[name]["state"] == "high" else "vol"}): state i_short= (amps into a short) in port(...) of the device model of {part}'
                ),
            )
        )
    value = _span(worst, 'mA', 1e3) if drivers else 'no driver'
    note = (
        f'{said} drive against each other with up to {_n(max(worst), 1e3)} mA{seen}'
        if opposed and worst
        else f'No two drivers of opposite level reach {p["net"]}'
    )
    return _settle(
        dict(
            what='contention',
            net=p['net'],
            drivers={name: port['state'] for name, port in drivers.items()},
            bound={name: port.get('bound') for name, port in drivers.items()},
            receivers=receivers,
            value=value,
            note=note,
        ),
        found,
        failures,
    )


def _elements(graph, ref, kinds):
    """The elements a part's current or state is read from: not its junction or its internal joins."""
    return [
        e
        for e in graph.elements
        if e.kind in kinds and ref in (e.ref, graph.device(e.ref)[0]) and not {'junction', 'internal'} & set(e.tags)
    ]


def _current(graph, mode, p):
    ref = p['ref']
    kind = is_kind(graph, ref, *KINDS)
    elements = _elements(graph, ref, ('R', 'D', 'SW'))
    if kind['status'] != 'pass' or not elements:
        return [
            kind
            if kind['status'] != 'pass'
            else dict(kind, status='fail', reason=f'{ref} has no element a current flows through')
        ]
    found = solve(graph, mode, refs=[ref])
    ends = (elements[0].a, elements[0].b)  # channel and body diode lie between the same two nodes
    signed = [(label(graph, e), 1 if (e.a, e.b) == ends else -1) for e in elements if {e.a, e.b} == set(ends)]
    amps = [abs(sum(sign * sample['currents'].get(name, 0.0) for name, sign in signed)) for sample in found['samples']]
    failures = []
    if amps and p['max_ma'] is not None and max(amps) * 1e3 > p['max_ma']:
        failures.append(f'{ref} carries up to {_n(max(amps), 1e3)} mA, limit {p["max_ma"]} mA')
    if amps and p['min_ma'] is not None and min(amps) * 1e3 < p['min_ma']:
        failures.append(f'{ref} carries as little as {_n(min(amps), 1e3)} mA, at least {p["min_ma"]} mA expected')
    return _settle(
        dict(what='current', ref=ref, value=_span(amps, 'mA', 1e3), note=f'{ref} carries {_span(amps, "mA", 1e3)}'),
        found,
        failures,
    )


def _resistance(graph, mode, p):
    """The resistance the node sees in each solved corner (solve's thevenin), against the bounds."""
    node = p['node']
    found = solve(graph, mode, [node], thevenin=True)
    ohms = [sample['ohms'][node] for sample in found['samples'] if sample['ohms'].get(node) is not None]
    if found['samples'] and len(ohms) < len(found['samples']) and node not in found['floating']:
        found['floating'][node] = ''
    failures = []
    if ohms and p['max_ohm'] is not None and max(ohms) > p['max_ohm']:
        failures.append(f'{node} sees up to {si(max(ohms), "ohm")}, limit {si(p["max_ohm"], "ohm")}')
    if ohms and p['min_ohm'] is not None and min(ohms) < p['min_ohm']:
        failures.append(f'{node} sees as little as {si(min(ohms), "ohm")}, at least {si(p["min_ohm"], "ohm")} expected')
    span = f'{si(min(ohms), "ohm")}..{si(max(ohms), "ohm")}' if ohms else 'not solved'
    return _settle(
        dict(
            what='resistance',
            node=node,
            value=span,
            ohms=[float(f'{min(ohms):.6g}'), float(f'{max(ohms):.6g}')] if ohms else None,
            note=f'{node} sees {span} with the rails at zero and the switches as solved',
        ),
        found,
        failures,
    )


def _state(wanted):
    def check(graph, mode, p):
        ref = p['ref']
        kind = is_kind(graph, ref, *_SWITCHED)
        names = [label(graph, e) for e in _elements(graph, ref, ('SW',))]
        if kind['status'] != 'pass' or not names:
            return [
                kind if kind['status'] != 'pass' else dict(kind, status='fail', reason=f'{ref} has no switched path')
            ]
        found = solve(graph, mode, refs=[ref])
        # a switch the cut leaves out is one the mode states off (or a manual one open by default)
        states = sorted({sample['states'].get(name, 'off') for sample in found['samples'] for name in names})
        failures = [
            f'{ref} is {state}, expected {wanted}' + ('' if len(states) == 1 else ' at every corner')
            for state in states
            if state != wanted
        ]
        return _settle(
            dict(
                what=wanted, ref=ref, value=', '.join(states) or 'not solved', note=f'{ref} is {wanted} at every corner'
            ),
            found,
            failures,
        )

    return check


def _ratings(graph, mode, p):
    """|Vgs| and |Vds| of a FET at every solved corner against vgs_max and vds_max."""
    ref = p['ref']
    kind = is_kind(graph, ref, 'nmos', 'pmos')
    if kind['status'] != 'pass':
        return [kind]
    ends = {role: graph.terminal(ref, role) for role in ('g', 's', 'd')}
    if any(c['status'] == 'fail' or 'node' not in c for c in ends.values()):
        return [c for c in ends.values() if c['status'] == 'fail' or 'node' not in c]
    part, device = graph.device(ref)
    nodes = {role: c['node'] for role, c in ends.items()}
    found = solve(graph, mode, list(dict.fromkeys(nodes.values())))
    failures, gaps, seen = [], [], []
    for name, (a, b), limit in (('Vgs', ('g', 's'), 'vgs_max'), ('Vds', ('d', 's'), 'vds_max')):
        volts = [
            abs(s['volts'][nodes[a]] - s['volts'][nodes[b]])
            for s in found['samples']
            if nodes[a] in s['volts'] and nodes[b] in s['volts']
        ]
        if not volts:
            continue
        seen.append(f'|{name}| up to {_n(max(volts))} V')
        rating = device.props.get(limit)
        if rating is None:
            gaps.append((part, f'{ref}: {limit} is not stated: state {limit}= in its device model'))
        elif max(volts) > rating:
            failures.append(f'{ref} |{name}| reaches {_n(max(volts))} V, rated {_n(rating)} V ({limit})')
    said = ', '.join(seen) or 'not solved'
    check = dict(what='ratings', ref=ref, value=said, note=f'{ref}: {said}')
    checks = _settle(check, found, failures)
    if gaps and checks[0]['status'] != 'fail':        # a missing rating before any other gap: it is the remedy
        checks[0] = missing(checks[0], *gaps)
    elif checks[0]['status'] == 'pass':
        claim = graph.claim(ref, 'electrical', ('vgs_max', 'vds_max'))
        if claim['status'] != 'verified':
            checks[0] = dict(checks[0], status='unverified', reason=claim['reason'], unverified=[claim])
    return checks


# ---- Part 4: readings as a condition varies: check points and crossings ----


def _crossings(x, threshold, span):
    """((first, last, nominal), None) where x(c, end) crosses threshold (min, typ, max) as c sweeps the span; end 0:
    the lowest value over the tolerance corners, 1: the nominal corner, 2: the highest. first and last bound every
    corner, nominal is the nominal corner at the typical threshold (None when it does not cross within the span). x is
    monotonic in c. (None, the side it stays on) when no corner crosses."""
    low, high = span
    sign = 1 if x(high, 1) >= x(low, 1) else -1
    near, far = (2, 0) if sign > 0 else (0, 2)  # the ends that reach the threshold first and leave it last
    tl, th = sorted((sign * threshold[0], sign * threshold[2]))
    entered, left, reached = (
        (lambda c: sign * x(c, near) - tl),
        (lambda c: sign * x(c, far) - th),
        (lambda c: sign * (x(c, 1) - threshold[1])),
    )
    if entered(high) < 0 or left(low) > 0:
        return None, 'below' if (entered(high) < 0) == (sign > 0) else 'above'
    tolerance = (high - low) * TOLERANCE
    return (
        low if entered(low) >= 0 else _root(entered, low, high, tolerance),
        high if left(high) <= 0 else _root(left, low, high, tolerance),
        _root(reached, low, high, tolerance) if reached(high) >= 0 > reached(low) else None,
    ), None


def _root(f, a, b, tolerance):
    """Where an increasing f crosses 0 between a (below) and b, within the tolerance (Illinois false position)."""
    fa, fb, kept = f(a), f(b), 0
    while b - a > tolerance:
        c = min(max((a * fb - b * fa) / (fb - fa), a + tolerance / 4), b - tolerance / 4)
        fc = f(c)
        if fc >= 0:
            b, fb, fa, kept = c, fc, fa / 2 if kept == 1 else fa, 1
        else:
            a, fa, fb, kept = c, fc, fb / 2 if kept == -1 else fb, -1
        if abs(fc) < 1e-12:
            return c
    return (a + b) / 2


class _Unsolved(Exception):
    def __init__(self, found=None):
        super().__init__()
        self.found = found


class _Reading:
    """A reading (modes.reading) on the DC solution as one condition varies: its thresholds (low, typ, high) with the
    one reference they are shares of, the net over that reference at every tolerance corner, its band, the margin
    to the band's thresholds and where it crosses a threshold. expect.points and expect.crossings are its two views."""

    def __init__(self, graph, mode, p):
        self.graph, self.mode, self.vary, reads = graph, mode, p['vary'], p['reads']
        self.node, self.bands, self.solved, self.thresholds = reads['node'], reads['bands'], {}, {}
        self.gaps, self.claims, self.limits, self.problems = [], [], [], []
        refs = set()
        for bound in dict.fromkeys(_key(t) for band in self.bands.values() for t in band if t is not None):
            found = self._threshold(bound, reads)
            if found:
                self.thresholds[bound] = found[0]
                refs.add(found[1])
        self.ref = refs.pop() if len(refs) == 1 else None
        if len(refs) > 0:
            self.gaps.append(
                dict(
                    parts=[],
                    reason=f'the thresholds of the reading of {self.node} refer to different nets: read them separately',
                )
            )

    def _threshold(self, bound, reads):
        if not isinstance(bound, str):
            return _three(bound), reads['ratio_of']
        check, index = port(self.graph, reads['of'])
        part = self.graph.device(check['ref'])[0]
        if index is None:
            self.problems.append(
                check
                if check['status'] != 'pass'
                else dict(check, status='fail', reason=f'{reads["of"]} is not a port of the device model of {part}')
            )
            return None
        element = self.graph.elements[index]
        stated, supply = (element.value.get('thresholds') or {}).get(bound), supplies(self.graph, element)[0]
        if stated is None or supply is None:
            self.gaps.append(
                dict(
                    parts=[part],
                    ref=part,
                    reason=(
                        f"{reads['of']}: threshold {bound} is not stated: state thresholds={{'{bound}': share of its supply}} in port(...) of the device model of {part}"
                        if stated is None
                        else f'{reads["of"]}: threshold {bound} is a share of its supply: name the supply port with supply= in port(...) of {part}'
                    ),
                )
            )
            return None
        self.limits.append(dict(ref=part, property='thresholds', of=reads['of'], value={bound: stated}))
        self.claims.append(self.graph.claim(part, 'electrical', ['thresholds']))
        return _three(stated), supply

    def values(self, value, corners=None):
        """The net over the reference at one value of the condition: [nominal corner, the other corners solved...]."""
        key = (value, None if corners is None else tuple(tuple(sorted(c.items())) for c in corners))
        if self.gaps or self.problems:
            raise _Unsolved()
        if key not in self.solved:
            mode = dict(self.mode, conditions={**self.mode.get('conditions', {}), self.vary: value})
            found = self.solved[key] = solve(
                self.graph, mode, [self.node, *([self.ref] if self.ref else [])], corners=corners
            )
            if len(self.solved) == 1:
                self.claims += found['claims']
                self.limits += found['limits']
            if found['gaps'] or found['problems'] or self.node in found['floating'] or not found['samples']:
                raise _Unsolved(found)
            if self.ref and self.ref not in found['samples'][0]['volts']:
                self.gaps.append(
                    dict(
                        parts=[],
                        reason=f'{self.ref} has no level in mode {self.mode["name"]}: state it with m.rail({self.ref!r}, volts)',
                    )
                )
                raise _Unsolved()
        found = self.solved[key]
        return [s['volts'][self.node] / (s['volts'][self.ref] if self.ref else 1.0) for s in found['samples']], found

    def x(self, span, fast=True):
        """x(c, end) for _crossings. fast: only the two corners lowest and highest at the start of the span are solved;
        x.verify(values) checks them against every corner at the end of the span and at the values given."""
        v, found = self.values(span[0])
        chosen = (
            [found['samples'][pick(range(len(v)), key=v.__getitem__)]['corner'] for pick in (min, max)]
            if fast
            else None
        )

        def x(c, end):
            if end == 1:
                return self.values(c, [])[0][0]
            return (
                self.values(c, chosen[end // 2 : end // 2 + 1])[0][1]
                if chosen
                else (min, max)[end // 2](self.values(c)[0])
            )

        x.verify = lambda points: (
            not chosen
            or all(
                math.isclose(min(self.values(c)[0]), x(c, 0), rel_tol=1e-9)
                and math.isclose(max(self.values(c)[0]), x(c, 2), rel_tol=1e-9)
                for c in (span[1], *points)
            )
        )
        return x

    def band(self, value, end=1):
        """The band a value lies in against the thresholds at `end` (1: typical); '-' in none."""
        inside = lambda t, above: (
            t is None or (value >= self.thresholds[_key(t)][end] if above else value < self.thresholds[_key(t)][end])
        )
        return next(
            (name for name, (lower, upper) in self.bands.items() if inside(lower, True) and inside(upper, False)), '-'
        )

    def margin(self, low, high, band):
        """How far the values low..high lie inside the band against the whole tolerance of its thresholds (negative:
        outside at some corner)."""
        lower, upper = self.bands[band]
        sides = ([low - self.thresholds[_key(lower)][2]] if lower is not None else []) + (
            [self.thresholds[_key(upper)][0] - high] if upper is not None else []
        )
        return min(sides, default=math.inf)

    def said(self, value):
        return f'{value * 100:.4g} %' if self.ref else f'{_n(value)} V'

    def between(self, low, high):
        return f'{low * 100:.4g}..{high * 100:.4g} %' if self.ref else f'{_n(low)}..{_n(high)} V'

    def threshold(self, bound):
        low, typ, high = self.thresholds[_key(bound)]
        name = f'{bound} ' if isinstance(bound, str) else ''
        return (
            f'{name}({self.said(typ)}'
            + (f' of {self.ref}' if self.ref else '')
            + (f', {self.between(low, high)}' if low != high else '')
            + ')'
        )

    def basis(self):
        """What the part behaviours the solution rests on are: 'J_NTC ohms: B-value estimate (...)'."""
        return '; '.join(f'{m["of"]} {m["property"]}: {m["basis"]}' for m in self.limits if m.get('basis'))

    def unsolved(self, stop, what):
        found = stop.found or dict(gaps=[], problems=[], floating={})
        failing = (
            [f'{self.node} floats: nothing but leakage holds it, no resistive path to a rail or a driver']
            if self.node in found['floating']
            else []
        ) + [g['reason'] for g in self.problems + found['problems']]
        check = dict(what=what, node=self.node, value='not solved', limits=self.limits)
        if failing:
            return [dict(check, status='fail', reason='; '.join(failing))]
        return [
            settle(
                check, self.claims, self.gaps + found['gaps'] or [dict(parts=[], reason=f'{self.node} is not solved')]
            )
        ]


def _key(bound):
    return tuple(bound) if isinstance(bound, list) else bound


def _points(graph, mode, p):
    """expect.points: the reading at each point, its band at every corner and the margin."""
    r, table, failures = _Reading(graph, mode, p), [], []
    try:
        for value, expected in p['at']:
            v = r.values(value)[0]
            low, nominal, high = min(v), v[0], max(v)
            read, margin = r.band(nominal), r.margin(low, high, expected)
            table.append(
                dict(
                    at=_n(value),
                    expected=expected,
                    read=read,
                    value=f'{r.said(nominal)} ({r.between(low, high)})',
                    margin=f'{margin * 100:+.1f} %' if r.ref else f'{_n(margin)} V',
                    status='pass' if margin >= 0 else 'fail',
                )
            )
            if margin < 0:
                corners = sorted({r.band(low, 2), r.band(high, 0), r.band(low, 0), r.band(high, 2)} - {expected, '-'})
                failures.append(
                    f'At {p["vary"]} {_n(value)} {r.node} reads {read} at {r.said(nominal)}, expected {expected}'
                    + (
                        f'; a tolerance corner reads {" or ".join(corners)} (margin {table[-1]["margin"]})'
                        if read == expected
                        else ''
                    )
                )
    except _Unsolved as stop:
        return r.unsolved(stop, 'points')
    basis = r.basis()
    check = dict(
        what='points',
        node=r.node,
        vary=p['vary'],
        table=table,
        limits=r.limits,
        value='; '.join(
            f'{row["at"]}: {row["read"]}' + ('' if row['status'] == 'pass' else ' (fail)') for row in table
        ),
    )
    if failures:
        return [dict(check, status='fail', reason='. '.join(failures) + (f'. Resting on {basis}' if basis else ''))]
    return [
        settle(
            dict(
                check,
                note=f'{len(table)} points of {p["vary"]}: each in its band at every corner.'
                + (f' Resting on {basis}.' if basis else ''),
            ),
            r.claims,
        )
    ]


def _crossing(graph, mode, p):
    """expect.crossings: where the reading crosses each threshold named in within, over the span."""
    r, span, checks, values = _Reading(graph, mode, p), tuple(p['span']), [], []
    try:
        for bound, low, high in p['within']:
            x = r.x(span)
            crossed, side = _crossings(x, r.thresholds[_key(bound)], span)
            if crossed and not x.verify(crossed[:2]):
                x = r.x(span, fast=False)
                crossed, side = _crossings(x, r.thresholds[_key(bound)], span)
            check = dict(what='crossing', node=r.node, threshold=bound, vary=p['vary'], within=[low, high])
            if crossed is None:
                values.append(f'{bound} never')
                start = r.values(span[0])[0]
                checks.append(
                    dict(
                        check,
                        figure=values[-1],
                        status='fail',
                        reason=(
                            f'{r.node} never crosses {r.threshold(bound)} for {p["vary"]} {_n(span[0])}..{_n(span[1])}: it stays {side} it '
                            f'({r.between(min(start), max(start))} at {_n(span[0])})'
                        ),
                    )
                )
                continue
            first, last, nominal = crossed
            around, typical = (
                f'{_end(first, span)}..{_end(last, span)}',
                '-' if nominal is None else _n(round(nominal, 1)),
            )
            values.append(f'{bound} {typical} ({around})')
            check.update(at=nominal and round(nominal, 3), span=[round(first, 3), round(last, 3)], figure=values[-1])
            checks.append(
                dict(
                    check,
                    status='fail',
                    reason=f'{r.node} crosses {r.threshold(bound)} at {p["vary"]} {around} (nominal {typical}), '
                    f'outside {_n(low)}..{_n(high)}',
                )
                if first < low or last > high
                else settle(
                    dict(check, note=f'{r.node} crosses {r.threshold(bound)} at {p["vary"]} {around}.'), r.claims
                )
            )
    except _Unsolved as stop:
        return r.unsolved(stop, 'crossing')
    basis = r.basis()
    summary = settle(
        dict(
            what='crossings',
            node=r.node,
            vary=p['vary'],
            span=list(span),
            value='; '.join(values),
            limits=r.limits,
            note=f'Swept {p["vary"]} {_n(span[0])}..{_n(span[1])} at every tolerance corner; the net is taken to change '
            f'monotonically.' + (f' Resting on {basis}.' if basis else ''),
        ),
        r.claims,
    )
    return [summary, *checks]


# ---- Part 5: edge times, and preconditions ----


def _end(value, span):
    return f'<={_n(span[0])}' if value == span[0] else f'>={_n(span[1])}' if value == span[1] else _n(round(value, 1))


_RC = (
    'first-order RC estimate: the resistance the net sees in the settled state times its capacitance; no Miller plateau '
    'unless qg is given, no transmission-line effects'
)


def _edge(kind):
    """settles, rise or fall: the worst time over the solved corners for the net to cross its threshold, from the level
    it starts at towards the level it settles at in this mode, as R_th C ln((V_end - V_start) / (V_end - V_threshold)).
    R_th is what the net sees in each corner's settled state; C is graph.load plus the mode's stated capacitance."""

    def check(graph, mode, p):
        node, to = p['node'], p['to']
        found = solve(graph, mode, [node], thevenin=True)
        load = graph.load(node, stated=mode.get('capacitance', {}).get(node, 0.0))
        for gap in load.get('unverified', ()):
            found['claims' if 'claim' in gap else 'gaps'].append(gap)
        ends = [
            v for volts, tol in mode['rails'].values() for v in (volts - abs(volts) * tol, volts + abs(volts) * tol)
        ]
        final = [sample['volts'].get(node) for sample in found['samples']]
        if kind == 'settles':
            before = solve(graph, p['after'], [node])
            for key in ('gaps', 'claims', 'problems'):
                found[key] += before[key]
            span = None if node in before['floating'] else before['nodes'].get(node)
            if span is None and not before['gaps']:
                found['gaps'].append(
                    dict(parts=[], reason=f'{node} has no level in mode {p["after"]["name"]} to start from')
                )
            rising = (
                to == 'vih'
                if isinstance(to, str)
                else bool(span and final and final[0] is not None and final[0] > sum(span) / 2)
            )
            start = span and (span[0] if rising else span[1])
        else:
            rising = kind == 'rise'
            start = p['start'] if p['start'] is not None else (min if rising else max)(ends, default=0.0)
        limits = _threshold(graph, found, p['of'], to) if isinstance(to, str) else [to] * len(final)
        sign, times, never = 1 if rising else -1, [], []
        for sample, end, vth in (
            zip(found['samples'], final, limits or ()) if start is not None and 'farads' in load else ()
        ):
            ohms = sample['ohms'][node]
            if end is None or ohms is None:
                continue
            if sign * (end - vth) <= 0:
                never.append((sign * (end - vth), end, vth))
            else:
                times.append(
                    (
                        0.0
                        if sign * (start - vth) >= 0
                        else ohms * load['farads'] * math.log((end - start) / (end - vth)),
                        ohms,
                        vth,
                    )
                )
        way, past = ('rises', 'above') if rising else ('falls', 'below')
        said = lambda vth: f'{to.upper()} {_n(vth)} V of {p["of"]}' if isinstance(to, str) else f'{_n(vth)} V'
        check, failures = dict(what=kind, node=node, value='not solved', start=start, rising=rising), []
        if never:
            _, end, vth = min(never)
            failures.append(f'{node} settles at {_n(end)} V in mode {mode["name"]}, never {past} {said(vth)}')
        if times:
            seconds, ohms, vth = max(times)
            basis = f'R_th {si(ohms, "ohm")} times {si(load["farads"], "F")}: {_RC}'
            timed = bounded(
                check,
                seconds,
                max_s=p['within_s'],
                remedy='lower the resistance or the capacitance on the net, or drive it',
                said=f'{node} {way} from {_n(start)} V {past} {said(vth)} in {si(seconds, "s")} at worst ({basis})',
            )
            failures += [timed['reason']] if timed['status'] == 'fail' else []
            check = dict(
                check,
                value=timed['value'],
                seconds=timed['seconds'],
                ohms=float(f'{ohms:.6g}'),
                farads=load['farads'],
                threshold=vth,
                note=f'{node} {way} {past} {said(vth)} in {si(seconds, "s")} at worst, within {si(p["within_s"], "s")} ({basis})',
            )
        return [*_settle(check, found, failures), load]

    return check


def _preconditions(graph, mode, p):
    said = '; '.join(f'{kind}: {text}' for kind, text in mode['assumptions'])
    return [
        dict(
            what='preconditions',
            assumptions=mode['assumptions'],
            status='unverified',
            value=f'{len(mode["assumptions"])} assumed',
            reason=f'mode {mode["name"]} rests on preconditions the hardware cannot show: {said}',
        )
    ]


# ---- Part 6: rows and report sections ----

_EXPECT = dict(
    level=_level,
    margin=_margin,
    contention=_contention,
    current=_current,
    resistance=_resistance,
    enabled=_enabled,
    disabled=_enabled,
    on=_state('on'),
    off=_state('off'),
    ratings=_ratings,
    settles=_edge('settles'),
    rise=_edge('rise'),
    fall=_edge('fall'),
    points=_points,
    crossings=_crossing,
    preconditions=_preconditions,
)


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per declared expectation {id, expect, params, source, mode}, on any Graph (one board, or the
    joined graph of a system). Evidence: mode, expectation, conditions (the mode as declared), expected, source
    and the checks, the first of which holds what was solved, the limits used and the value judged. An expectation
    this pcbdc does not know is an unverified row."""

    def unknown(graph, mode, p, expect):
        return [
            dict(
                what='expectation', status='unverified', reason=f'mode expectation {expect} is not known to this PCBDC'
            )
        ]

    return [
        row(
            graph,
            item['id'],
            _EXPECT.get(item['expect'], lambda *a: unknown(*a, item['expect']))(graph, item['mode'], item['params']),
            mode=item['mode']['name'],
            expectation=item['expect'],
            conditions=item['mode'],
            expected=item['params'],
            source=item['source'],
        )
        for item in items
    ]


@report_section('points')
def points_section(subject: object, rows: Iterable[Report]) -> list[Report] | None:
    """The check points of expect.points as one truth table: per value of the condition, per build option (or 'read'
    on a board without options) the band read and its margin; FAIL where a corner leaves the band expected."""
    cells, columns = {}, []
    for r in (r for r in rows if r['evidence'].get('expectation') == 'points'):
        tables = {
            name + (' (forbidden)' if o.get('forbidden') else ''): o['table']
            for name, o in r['evidence'].get('options', {}).items()
            if o.get('table')
        } or {'read': r['evidence']['checks'][0].get('table') or []}
        for name, table in tables.items():
            columns += [name] if name not in columns else []
            for p in table:
                cells.setdefault((r['evidence']['expected']['vary'], float(p['at'])), {})[name] = (
                    f'{p["read"]} {p["margin"]}'
                    + (
                        ''
                        if p['status'] == 'pass'
                        else ' FAIL' + (f', expected {p["expected"]}' if p['read'] != p['expected'] else '')
                    )
                )
    return [
        dict(at=f'{vary} {_n(value)}', **{name: line.get(name, '-') for name in columns})
        for (vary, value), line in sorted(cells.items())
    ] or None


@report_section('modes')
def section(subject: object, rows: Iterable[Report]) -> list[Report] | None:
    """Per mode row: mode, expectation, subject, status and the solved value."""
    return [
        dict(
            mode=r['evidence']['mode'],
            expectation=r['evidence']['expectation'],
            row=r['id'],
            status=r['status'],
            solved=r['evidence']['checks'][0].get('value', ''),
        )
        for r in rows
        if 'conditions' in r['evidence']
    ] or None
