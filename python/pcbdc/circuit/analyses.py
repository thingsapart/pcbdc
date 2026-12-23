# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Analyses: what a circuit must do over time or over frequency, declared on top of an operating mode, and the
SPICE models of parts as part facts. Data only: this file knows no simulator. An outside simulator (pcbdc.sim,
which drives ngspice) runs the analyses on request and its verdicts are stored; compiling and checking read them.

    m = board.circuit.mode('power-on', reason='button pressed on battery').rail(n['VBAT'], 3.7, tol=0.1)
    t = board.circuit.transient('latch', mode=m, stop_s=0.2)          # rails, drives and states from the mode
    t.pulse('SW1', at_s=0.01, for_s=0.05)                               # the button, pressed for 50 ms
    t.expect.below(n['VOUT'], 3.8, reason='never above the battery')    # row circuit:sim:latch:below:VOUT
    t.expect.reaches(n['VOUT'], 3.3, within_s=0.03)                     # crosses 3.3 V by 30 ms
    t.load(n['VOUT'], amps=0.01, to_a=0.2, at_s=0.1, rise_s=1e-6)       # a load step from 10 mA to 200 mA
    f = board.circuit.ac('filter', mode=m, drive=n['IN'], start_hz=10, stop_hz=1e6)
    f.expect.corner(n['OUT'], within_hz=(900, 1300))                    # the -3 dB point
    Q = with_model(nmos(g=1, s=2, d=3), spice_model(TEXT, source='maker model rev B', reviewed='name, date'))

Each expectation is one declaration under intent['circuit_analyses'], {id, analysis, expect, params, source}, where
analysis holds the mode as declared, the stimuli and the sweep. Its row is the verdict pcbdc.sim stored for exactly
this content (the netlist, the devices with their models, the declaration); without one the row is unverified and
says to run `pcbdc sim BOARD`. A model nobody reviewed, a part without the model it needs or a pin whose behaviour
is unknown leave a row unverified: they never let it pass.

Parts
  1. Declaring an analysis: transient (state, drive, rail, pulse), ac; source_impedance and load (both kinds)
  2. What must hold: t.expect (below, above, reaches, settles, value), a.expect (gain, phase, corner, impedance)
  3. SPICE models as part facts: spice_model, ideal, with_model, model_of
  4. Verdicts: the content key, the verdict store, simulating() (with a layout: layout rows, not stored), the
     evaluator and the report section
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pcbdc.board import DesignError
from pcbdc.circuit.contracts import row
from pcbdc.circuit.devices import Device, dump, given
from pcbdc.circuit.modes import Mode, mode
from pcbdc.circuit.spec import SIMULATORS, evaluator, extension, report_section
from pcbdc.project import authored_at, cache_root

if TYPE_CHECKING:
    from typing import Self

    from pcbdc.board import NetRef, PinRef, Report, RequirementClass
    from pcbdc.circuit.graph import Graph
    from pcbdc.circuit.modes import Scope

KEY = 'circuit_analyses'
STARTS = ('operating-point', 'zero')  # a transient starts from the DC solution, or with every capacitor empty
LEVELS = ('high', 'low', 'released')
SWITCHES = ('open', 'closed', 'on', 'off')

# ---- Part 1: declaring an analysis ----


@extension('transient')
def transient(
    scope: Scope,
    name: str,
    *,
    mode: Mode,
    stop_s: float,
    step_s: float | None = None,
    start: str = 'operating-point',
    reason: str = '',
) -> Transient:
    """A transient analysis from 0 to stop_s seconds in the conditions of `mode` (its rails, driven and released
    pins and switch states hold at time 0). step_s: the largest time step (default stop_s / 1000). start:
    'operating-point' (the DC solution of the mode at time 0) or 'zero' (every capacitor empty, every source at its
    value at time 0: a power-up)."""
    return Transient(scope, name, mode, reason, stop_s=stop_s, step_s=step_s, start=start)


@extension('ac')
def ac(
    scope: Scope,
    name: str,
    *,
    mode: Mode,
    start_hz: float,
    stop_hz: float,
    drive: NetRef | None = None,
    inject: NetRef | None = None,
    at: PinRef | None = None,
    points: int = 20,
    reason: str = '',
) -> AC:
    """A small-signal AC analysis around the DC solution of `mode`, from start_hz to stop_hz with `points` per
    decade. Exactly one source: drive= a net (a 1 V source on it: gains are relative to it) or inject= a net (1 A
    into it: the voltage there is its impedance). at= 'REF.PIN', a pin on that net: where the source sits on the
    routed copper when the analysis is evaluated with a layout (`pcbdc sim BOARD --layout`); on the netlist the
    whole net is one node and at= changes nothing."""
    if (drive is None) == (inject is None):
        raise DesignError(f'ac {name}: give exactly one of drive= (a 1 V source) and inject= (1 A into a net)')
    if at is not None and (not isinstance(at, str) or '.' not in at):
        raise DesignError(f"ac {name}: at= is a pin 'REF.PIN' on the driven or injected net")
    return AC(
        scope,
        name,
        mode,
        reason,
        start_hz=start_hz,
        stop_hz=stop_hz,
        points=points,
        drive=drive and scope.net(drive),
        inject=inject and scope.net(inject),
        **({} if at is None else dict(at=at)),
    )


@extension('supply_impedance')
def supply_impedance(
    scope: Scope,
    name: str,
    *,
    at: PinRef,
    source: PinRef,
    volts: float,
    ground: NetRef | PinRef,
    ohms: float,
    henries: float = 0.0,
    start_hz: float,
    stop_hz: float,
    tol: float = 0.0,
    points: int = 20,
    reason: str = '',
) -> AC:
    """The impedance a supply pin sees over frequency, the usual way to judge its decoupling, as one AC analysis
    with a mode of its own (both named `name`): the supply enters at the pin `source` (a regulator's output, a
    connector pin) at `volts` behind ohms and henries (the regulator's output impedance), `ground` is 0 V, and 1 A
    is injected at the pin `at`. Every capacitor, ferrite and resistor on the rail is in the deck; with a layout the
    copper between `source`, the capacitors and `at` separates them. Returns the AC analysis:

        z = board.circuit.supply_impedance('iovdd', at='U1.42', source='U5.3', volts=3.3, ground=n['GND'],
                                           ohms=0.02, henries=5e-9, start_hz=1e5, stop_hz=1e8)
        z.expect.impedance(max_ohm=0.5, band=(1e5, 1e8), reason='50 mV over a 100 mA step')"""
    m = mode(scope, name, reason=reason or f'{source} supplies {at}')
    m.rail(ground, 0).rail(source, volts, tol=tol)
    z = ac(scope, name, mode=m, inject=_net_at(scope, at, name), at=at, start_hz=start_hz, stop_hz=stop_hz,
           points=points, reason=reason)  # fmt: skip
    return z.source_impedance(scope.pin(source), ohms=ohms, henries=henries)


def _net_at(scope, pin, name):
    """The net a pin 'REF.ROLE' or 'REF.PAD' is bound to, for an analysis named by a pin."""
    ref, _, role = scope.pin(pin).rpartition('.')
    component = scope.board.components[ref]
    logical = (
        role if role in component.pin_map else next((k for k, p in component.pin_map.items() if p.number == role), None)
    )
    net = component.connections.get(logical) if logical else None
    if net is None:
        raise DesignError(
            f'supply_impedance {name}: {pin} is bound to no net yet: bind it before declaring the analysis'
        )
    return net


class _Analysis:
    """What transient and AC analyses share: the mode they start from, source impedances, the declaration."""

    kind = ''

    def __init__(self, scope: Scope, name: object, mode: Mode, reason: str, **settings: Any) -> None:
        if not isinstance(mode, Mode) or getattr(mode._scope, 'board', None) is not getattr(scope, 'board', None):
            raise DesignError(f'{self.kind} {name}: mode= is a Mode declared on the same board')
        self._scope, self._mode = scope, mode
        self.data = dict(
            name=str(name), kind=self.kind, reason=reason, mode=mode.data, stimuli=[], impedances={}, **settings
        )
        self._check()

    def source_impedance(self, net: NetRef, *, ohms: float, henries: float = 0.0) -> Self:
        """A rail of the mode is no ideal source in this analysis: ohms (and henries) lie in series with it, a
        regulator's output impedance for a decoupling question. A rail the mode states at a pin is named by
        that pin."""
        net = net if isinstance(net, str) and net in self.data['mode']['rails'] else self._scope.net(net)
        if net not in self.data['mode']['rails'] or not ohms >= 0 or not henries >= 0 or not ohms + henries > 0:
            raise DesignError(f'{self.kind} {self.data["name"]}: source_impedance names a rail of the mode, ohms >= 0')
        self.data['impedances'][net] = [ohms, henries]
        return self

    def load(
        self,
        target: NetRef | PinRef,
        *,
        amps: float,
        to_a: float | None = None,
        at_s: float = 0.0,
        rise_s: float = 0.0,
        for_s: float | None = None,
        reference: NetRef | None = None,
    ) -> Self:
        """A current drawn from a net (or a pin 'REF.PIN': on the routed copper, at that pad) into `reference` (a
        net; default the common return of the mode's rails, SPICE node 0). Constant: amps. A step: to_a, reached
        rise_s after at_s. A pulse: a step that returns to amps for_s seconds after at_s, falling over rise_s. An AC
        analysis takes the constant form only: it sets the operating point the sweep is made around."""
        numbers = [x for x in (amps, to_a, at_s, rise_s, for_s) if x is not None]
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in numbers):
            raise DesignError(f'{self.kind} load: finite numbers, not {numbers}')
        if rise_s < 0 or at_s < 0 or (for_s is not None and (to_a is None or not for_s > rise_s)):
            raise DesignError(f'{self.kind} load: rise_s >= 0, at_s >= 0, and for_s > rise_s only with to_a=')
        if self.kind == 'ac' and (to_a is not None or at_s):
            raise DesignError('ac load: a constant current (amps=) only; steps and pulses belong in a transient')
        if self.kind == 'transient':
            self._time(at_s + (for_s if for_s is not None else rise_s))
        text = str(getattr(target, 'name', target))
        part = text.rpartition('.')[0]
        where = (
            dict(pin=self._scope.pin(target))
            if '.' in text and part in self._scope.board.components
            else dict(net=self._scope.net(target))
        )
        item = dict(what='load', **where, amps=amps, at_s=at_s, rise_s=rise_s)
        item.update(given(to_a=to_a, for_s=for_s, reference=reference and self._scope.net(reference)))
        self.data['stimuli'].append(item)
        return self

    def _declare(self, expect, subject, params, id, cls, reason):
        name = self.data['name']
        words = ' '.join(f'{k} {v}' for k, v in params.items() if v is not None and k != 'node')
        text = f'{self.kind.capitalize()} {name}: {subject} {expect} {words}'.rstrip() + (
            f': {reason}' if reason else ''
        )
        return self._scope.declare(
            KEY,
            id or f'circuit:sim:{name}:{expect}:{subject}',
            cls,
            text,
            analysis=self.data,
            expect=expect,
            params=params,
            source=authored_at(),
        )

    def _check(self):
        pass


class Transient(_Analysis):
    """t.state, t.drive, t.rail and t.pulse change a condition of the mode at a time (each returns t); t.expect.*
    declares what must hold and returns the row id circuit:sim:<analysis>:<expectation>:<net>."""

    kind = 'transient'

    def _check(self):
        stop, step, start = self.data['stop_s'], self.data['step_s'], self.data['start']
        if not stop > 0 or (step is not None and not 0 < step <= stop) or start not in STARTS:
            raise DesignError(
                f'transient {self.data["name"]}: stop_s > 0, 0 < step_s <= stop_s, start one of {", ".join(STARTS)}'
            )

    @property
    def expect(self) -> _TransientExpect:
        return _TransientExpect(self)

    def state(self, ref: str, state: str, *, at_s: float) -> Self:
        """A switch (or a transistor whose state the mode gives) goes open or closed at at_s."""
        if state not in SWITCHES:
            raise DesignError(f'transient state: one of {", ".join(SWITCHES)}, not {state!r}')
        return self._stimulus(dict(what='state', ref=self._scope.ref(ref), state=state, at_s=self._time(at_s)))

    def drive(self, pin: PinRef, level: str, *, at_s: float) -> Self:
        """A port of a part without a model steps to 'high', 'low' or 'released' at at_s."""
        if level not in LEVELS:
            raise DesignError(f'transient drive: one of {", ".join(LEVELS)}, not {level!r}')
        return self._stimulus(dict(what='drive', pin=self._scope.pin(pin), level=level, at_s=self._time(at_s)))

    def rail(self, net: NetRef, volts: float, *, at_s: float, rise_s: float = 0.0, from_v: float | None = None) -> Self:
        """A rail of the mode moves to `volts`, starting at at_s, linearly over rise_s seconds; from_v: its level
        until then (default: its level in the mode; from_v=0 with at_s=0: a power-up). Its tolerance in the mode
        scales every level it takes."""
        net = self._scope.net(net)
        if net not in self.data['mode']['rails'] or not rise_s >= 0:
            raise DesignError(f'transient rail: {net} is not a rail of mode {self.data["mode"]["name"]}, or rise_s < 0')
        item = dict(what='rail', net=net, volts=volts, at_s=self._time(at_s), rise_s=rise_s)
        return self._stimulus(dict(item, from_v=from_v) if from_v is not None else item)

    def pulse(self, target: str, *, at_s: float, for_s: float) -> Self:
        """A switch toggles from its state in the mode (or its default), or a port from its level in the mode (high
        <-> low), at at_s and back for_s seconds later: a button press, an enable pulse. target: REF or REF.PORT."""
        if not for_s > 0:
            raise DesignError('transient pulse: for_s > 0')
        self._time(at_s + for_s)
        part = str(target).rpartition('.')[0]
        pin = '.' in str(target) and part in self._scope.board.components
        item = dict(pin=self._scope.pin(target)) if pin else dict(ref=self._scope.ref(target))
        return self._stimulus(dict(what='pulse', **item, at_s=at_s, for_s=for_s))

    def _stimulus(self, item):
        self.data['stimuli'].append(item)
        return self

    def _time(self, seconds):
        if not 0 <= seconds <= self.data['stop_s']:
            raise DesignError(f'transient {self.data["name"]}: a time between 0 and stop_s, not {seconds}')
        return seconds


class AC(_Analysis):
    """a.expect.* declares what must hold over frequency and returns the row id
    circuit:sim:<analysis>:<expectation>:<net>."""

    kind = 'ac'

    def _check(self):
        d = self.data
        if not 0 < d['start_hz'] < d['stop_hz'] or not (isinstance(d['points'], int) and d['points'] >= 1):
            raise DesignError(f'ac {d["name"]}: 0 < start_hz < stop_hz and points >= 1 per decade')

    @property
    def expect(self) -> _ACExpect:
        return _ACExpect(self)


# ---- Part 2: what must hold ----


class _TransientExpect:
    """t.expect: what must hold over time. Every method takes id=, cls= (default hard) and reason=."""

    def __init__(self, analysis: Transient) -> None:
        self._a, self._scope = analysis, analysis._scope

    def below(
        self,
        node: NetRef,
        volts: float,
        *,
        after_s: float = 0.0,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The net never exceeds `volts` from after_s to the end, at every corner."""
        return self._level('below', node, volts, after_s, id, cls, reason)

    def above(
        self,
        node: NetRef,
        volts: float,
        *,
        after_s: float = 0.0,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The net never falls below `volts` from after_s to the end, at every corner."""
        return self._level('above', node, volts, after_s, id, cls, reason)

    def reaches(
        self,
        node: NetRef,
        volts: float,
        *,
        within_s: float,
        after_s: float = 0.0,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The net crosses `volts` (either way, from where it is at after_s) no later than within_s after after_s."""
        self._a._time(after_s + within_s)
        return self._declare('reaches', node, dict(volts=volts, within_s=within_s, after_s=after_s), id, cls, reason)

    def settles(
        self,
        node: NetRef,
        *,
        band: tuple[float, float],
        by_s: float,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """From by_s to the end the net stays within band=(low, high) volts."""
        self._a._time(by_s)
        return self._declare('settles', node, dict(band=_band(band, 'band'), by_s=by_s), id, cls, reason)

    def value(
        self,
        node: NetRef,
        *,
        at_s: float,
        between: tuple[float, float],
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The voltage of the net at at_s lies between=(low, high)."""
        self._a._time(at_s)
        return self._declare('value', node, dict(at_s=at_s, between=_band(between, 'between')), id, cls, reason)

    def _level(self, expect, node, volts, after_s, id, cls, reason):
        self._a._time(after_s)
        return self._declare(expect, node, dict(volts=volts, after_s=after_s), id, cls, reason)

    def _declare(self, expect, node, params, id, cls, reason):
        node = self._scope.net(node)
        return self._a._declare(expect, node, dict(node=node, **params), id, cls, reason)


class _ACExpect:
    """a.expect: what must hold over frequency. Gains are in dB of the net's voltage against the 1 V source of
    drive=; an impedance is the voltage the 1 A of inject= makes. Every method takes id=, cls= and reason=."""

    def __init__(self, analysis: AC) -> None:
        self._a, self._scope = analysis, analysis._scope

    def gain(
        self,
        node: NetRef,
        *,
        at_hz: float | None = None,
        band: tuple[float, float] | None = None,
        min_db: float | None = None,
        max_db: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The gain to the net at one frequency (at_hz) or everywhere in a band, between min_db and max_db."""
        self._needs('gain', 'drive')
        return self._declare(
            'gain', node, self._where(at_hz, band, min_db, max_db, 'min_db', 'max_db'), id, cls, reason
        )

    def phase(
        self,
        node: NetRef,
        *,
        at_hz: float,
        min_deg: float | None = None,
        max_deg: float | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The phase of the net against the source at at_hz, in degrees from -180 to 180."""
        self._needs('phase', 'drive')
        return self._declare(
            'phase', node, self._where(at_hz, None, min_deg, max_deg, 'min_deg', 'max_deg'), id, cls, reason
        )

    def corner(
        self,
        node: NetRef,
        *,
        within_hz: tuple[float, float],
        drop_db: float = 3.0,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The first frequency at which the gain has moved drop_db away from its value at start_hz (a low-pass
        falls, a high-pass rises) lies within within_hz=(low, high)."""
        self._needs('corner', 'drive')
        if not drop_db > 0:
            raise DesignError('expect.corner: drop_db > 0')
        within = [self._hz(f) for f in _band(within_hz, 'within_hz')]
        return self._declare('corner', node, dict(within_hz=within, drop_db=drop_db), id, cls, reason)

    def impedance(
        self,
        node: NetRef | None = None,
        *,
        max_ohm: float,
        at_hz: float | None = None,
        band: tuple[float, float] | None = None,
        id: str | None = None,
        cls: RequirementClass = 'hard',
        reason: str = '',
    ) -> str:
        """The impedance of the net (default: the injected one) at at_hz or everywhere in a band is at most max_ohm."""
        self._needs('impedance', 'inject')
        node = node if node is not None else self._a.data['inject']
        return self._declare(
            'impedance', node, self._where(at_hz, band, None, max_ohm, None, 'max_ohm'), id, cls, reason
        )

    def _needs(self, expect, source):
        if self._a.data[source] is None:
            raise DesignError(f'expect.{expect} needs an ac analysis with {source}=')

    def _hz(self, hz):
        if not self._a.data['start_hz'] <= hz <= self._a.data['stop_hz']:
            raise DesignError(f'ac {self._a.data["name"]}: {hz} Hz lies outside start_hz..stop_hz')
        return hz

    def _where(self, at_hz, band, low, high, low_name, high_name):
        if (at_hz is None) == (band is None) or (low is None and high is None):
            raise DesignError('an ac expectation needs at_hz= or band=, and a lower or an upper limit')
        where = (
            dict(at_hz=self._hz(at_hz)) if at_hz is not None else dict(band=[self._hz(f) for f in _band(band, 'band')])
        )
        return dict(where, **{k: v for k, v in ((low_name, low), (high_name, high)) if k})

    def _declare(self, expect, node, params, id, cls, reason):
        node = self._scope.net(node)
        return self._a._declare(expect, node, dict(node=node, **params), id, cls, reason)


def _band(pair, name):
    if len(pair) != 2 or not pair[0] < pair[1]:
        raise DesignError(f'{name}=(low, high) with low < high, not {pair!r}')
    return [float(pair[0]), float(pair[1])]


# ---- Part 3: SPICE models as part facts ----
# A model is a fact about the part like its pad roles: where it came from, a hash of its text, the range it is valid
# in and whether a person compared it with the datasheet. It is stored in the device's props under 'spice', so it
# travels into the compiled design with the device. Resistors, capacitors, inductors and switches need none.

_CARD = re.compile(r'^\s*\.(model|subckt)\s+(\S+)\s*(.*)$', re.IGNORECASE | re.MULTILINE)


def spice_model(
    text: str | None = None,
    *,
    file: str | Path | None = None,
    source: str,
    reviewed: str = '',
    pins: Sequence[str] | None = None,
    valid: Mapping[str, tuple[float, float]] | None = None,
) -> Report:
    """A SPICE model of one exact part: the text of one `.model` card or `.subckt` definition, inline or from a file
    (relative to the project's assets directory). source: the document or URL it is from; reviewed: who compared
    it with the datasheet (an agent says so: 'agent, awaiting human sign-off'), empty until someone did. pins: for a
    .subckt, the device roles in the order of its ports. valid: the ranges its source states it valid in, by
    condition ({'temperature_c': (-40, 125)}); a mode outside them leaves the row unverified."""
    if (text is None) == (file is None) or not source:
        raise DesignError('spice_model needs the text or a file=, and source=')
    if file is not None:
        text = _model_file(file).read_text()
    cards = _CARD.findall(text)
    if len(cards) != 1 and not (cards and cards[0][0].lower() == 'subckt'):
        raise DesignError(f'spice_model: one .model card or one .subckt definition, found {len(cards)}')
    kind, name, rest = cards[0][0].lower(), cards[0][1], cards[0][2]
    model = dict(kind=kind, name=name, text=text.strip() + '\n', source=source, reviewed=reviewed)
    if kind == 'model':
        model['type'] = re.match(r'([A-Za-z]+)', rest).group(1).upper() if re.match(r'[A-Za-z]', rest) else ''
    else:
        ports = rest.split()
        if pins is None or len(pins) != len([p for p in ports if '=' not in p]):
            raise DesignError(f'spice_model {name}: pins= names a device role for each of the ports {ports}')
        model['pins'] = [str(p) for p in pins]
    if valid:
        model['valid'] = {k: [float(v[0]), float(v[1])] for k, v in valid.items()}
    if file is not None:
        model['file'] = str(file)
    model['sha256'] = hashlib.sha256(model['text'].encode()).hexdigest()
    return model


def ideal(reason: str) -> Report:
    """A declared approximation in place of a maker's model, built from the device's own stated data (a diode from
    vf, a MOSFET as a level-1 model from vgs_th, vgs_on and rds_on, a BJT from vbe and hfe_min). The rows name it,
    and they rest on the electrical evidence of that data. reason: why the approximation is good enough here."""
    if not reason:
        raise DesignError('ideal() needs reason=: why an approximation is good enough for this part')
    return dict(ideal=True, reason=reason)


def with_model(device: Device, model: Report) -> Device:
    """The device with a SPICE model (spice_model) or a declared approximation (ideal). For an array, give each
    member its model before array()."""
    if device.kind == 'array':
        raise DesignError('with_model: give each member of an array its model before array()')
    return Device(device.kind, device.roles, {**device.props, 'spice': model}, device.evidence, device.height_mm)


def model_of(device: Device | None) -> Report | None:
    """The SPICE model or approximation of a device, None when it has none."""
    return device.props.get('spice') if device is not None else None


def _model_file(file):
    from pcbdc.project import Project  # the active project, at declaration time

    path = Path(file)
    if not path.is_absolute():
        path = Project.open().assets / path
    if not path.is_file():
        raise DesignError(f'spice_model: no file {path}')
    return path


# ---- Part 4: verdicts ----
# A verdict is the row pcbdc.sim produced for one expectation, stored under a key of everything it depends on that
# the board states: the declaration (without the source line), the netlist and every device with its model. The
# simulator's own identity and settings key its result cache (pcbdc.sim); the verdict records them.

_LIVE: contextvars.ContextVar[SimpleNamespace | None] = contextvars.ContextVar('simulating', default=None)


def content_key(graph: Graph, item: Mapping[str, Any]) -> str:
    """The key of the verdict of one declared expectation on one board's graph."""
    netlist = graph.netlist
    data = dict(
        item={k: v for k, v in item.items() if k != 'source'},
        netlist=netlist.to_dict(),
        devices=dump(netlist.devices),
    )
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=list).encode()).hexdigest()


def verdicts() -> Path:
    """Where verdicts are stored: <cache>/sim/verdicts ($PCBDC_CACHE_DIR, else .cache/ in the pcbdc checkout)."""
    return cache_root() / 'sim' / 'verdicts'


def store(key: str, verdict: Report) -> None:
    path = verdicts() / f'{key}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(verdict, sort_keys=True, indent=1))
    temporary.replace(path)


def stored(key: str) -> Report | None:
    try:
        return json.loads((verdicts() / f'{key}.json').read_text())
    except (OSError, ValueError):
        return None


@contextmanager
def simulating(only: Iterable[str] | None = None, layout: object = None) -> Iterator[None]:
    """Inside, evaluating a board's circuit rows runs its analyses through the registered simulator (all of them,
    or the analyses named in `only`) and stores each verdict. Outside, nothing is ever simulated.

    layout: the copper of a saved board (pcbdc.sim.extract.Layout). The analyses are then evaluated on it as well:
    the rows are layout rows with their own ids, returned but not stored as the netlist verdicts."""
    token = _LIVE.set(SimpleNamespace(only=None if only is None else set(only), layout=layout))
    try:
        yield
    finally:
        _LIVE.reset(token)


def layout_of_run() -> object:
    """The layout the current simulating() evaluates on, or None."""
    live = _LIVE.get()
    return None if live is None else live.layout


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per declared expectation: simulated now inside simulating(), else the stored verdict for this
    content, else unverified with what to run."""
    items = list(items)
    if len(graph.netlists) != 1:
        return [_unverified(graph, item, 'analyses are simulated per board, not across a system') for item in items]
    fresh = _simulate(graph, items) if _LIVE.get() is not None else {}
    if layout_of_run() is not None:
        return list(fresh.values())
    rows = []
    for item in items:
        key = content_key(graph, item)
        if item['id'] in fresh:
            store(key, fresh[item['id']])
        found = fresh.get(item['id']) or stored(key)
        if found is None:
            rows.append(
                _unverified(graph, item, f'not simulated for this content: run `pcbdc sim {graph.netlist.board}`')
            )
        else:
            rows.append(dict(found, evidence=dict(found['evidence'], source=item['source'])))
    return rows


def _simulate(graph, items):
    """{row id: row} of the items the current simulating() asks for, from the simulator each analysis names."""
    only, rows = _LIVE.get().only, {}
    asked = [item for item in items if only is None or item['analysis']['name'] in only]
    by_simulator = {}
    for item in asked:
        by_simulator.setdefault(item['analysis'].get('simulator', 'spice'), []).append(item)
    for name, chosen in by_simulator.items():
        if name not in SIMULATORS:
            reason = f'no simulator {name} is registered: import pcbdc.sim (pcbdc sim does)'
            rows.update({item['id']: _unverified(graph, item, reason) for item in chosen})
            continue
        rows.update({found['id']: found for found in SIMULATORS[name](graph, chosen)})
    return rows


def _unverified(graph, item, reason):
    return row(
        graph,
        item['id'],
        [dict(what='simulation', status='unverified', reason=reason)],
        **evidence(item),
    )


def evidence(item: Mapping[str, Any]) -> Report:
    """The evidence keywords every analysis row carries: analysis, expectation, expected, source."""
    return dict(
        analysis=item['analysis']['name'],
        kind=item['analysis']['kind'],
        expectation=item['expect'],
        expected=item['params'],
        source=item['source'],
    )


@report_section('analyses')
def section(subject: object, rows: Iterable[Report]) -> list[Report] | None:
    """Per analysis row: analysis, expectation, row, status and what was measured."""
    return [
        dict(
            analysis=r['evidence']['analysis'],
            expectation=r['evidence']['expectation'],
            row=r['id'],
            status=r['status'],
            measured=r['evidence']['checks'][0].get('value', ''),
        )
        for r in rows
        if 'analysis' in r['evidence'] and r['evidence'].get('checks')
    ] or None
