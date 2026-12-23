# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The part fact: which pad of the exact fitted part has which role, its properties and height, and the evidence
for it. Device models and evidence are plain JSON once serialised, so a compiled design evaluates like its source.

A Device says {role: pads} by physical pad number and is made by a constructor of kinds.py (resistor, nmos, ic,
...). Evidence says for which exact part the model was compared with which document, and which claims (pads,
electrical, mechanical) were compared. claim() gives the status of one claim for the part fitted at a reference:
verified, or unverified with the reason. Nothing is inferred about a part: without a model it contributes nothing.

    EV = Evidence('Maker', 'NFET-1', 'SOT-23', source='datasheet rev C: p.1 pinning', reviewed='name, date',
                  checked=('pads', 'electrical'))
    Q = nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.5), evidence=EV)
    claim('Q1', Q, {'mpn': 'NFET-1'}, 'pads')['status']    # 'verified'
    claim('Q1', Q, {'mpn': 'OTHER'}, 'pads')['reason']     # 'Q1: fitted OTHER; evidence is for NFET-1: re-review ...'

A property may be a behaviour in place of a number: a value that depends on the operating conditions a mode states
(m.condition(temperature_c=45)). It is stored as plain data and resolved where it is used (resolve):

    resistor(ohms=beta(10e3, 3435, tol=0.01, b_tol=0.01, source='NTC-1 datasheet p.2'))          # an NTC
    diode(a=1, k=2, vf=linear(0.65, -2e-3, spread=0.05, source='D-1 datasheet fig. 3'))           # Vf at temperature
    resistor(ohms=table({1: 200e3, 10: 30e3, 100: 5e3}, depends='light_lux', source='LDR-1 fig. 1'))

Parts
  1. Evidence and Device; array (several devices in one package); the JSON form of a device set
  2. Claim status of a model for the part fitted: claim, review
  3. Behaviours: beta, table, tempco, linear, behaviour (a sampled function)
  4. Behaviours at given conditions: at, resolve, and the registered helpers that compute them
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import KW_ONLY, asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Self, TypeAlias

from pcbdc.board import DesignError
from pcbdc.circuit.spec import BEHAVIOURS, KINDS, behaviour_helper, kind

if TYPE_CHECKING:
    from pcbdc.board import Report

# Shapes of the device constructors (kinds.py).
Pads: TypeAlias = str | int | Iterable[str | int]  # the pad or pads of one role, by footprint pad number
Range: TypeAlias = tuple[float, float]  # (min, max)
Height: TypeAlias = float | tuple[float, float]  # body height in mm: nominal, or (nominal, maximum)

CLAIMS = ('pads', 'electrical', 'mechanical')
_OPEN = dict(pads='pad map', electrical='electrical data', mechanical='mechanical data')


# ---- Part 1: Evidence and Device ----


def _strings(value):
    return (str(value),) if isinstance(value, (str, int)) else tuple(str(v) for v in value)


def given(**values: Any) -> dict[str, Any]:
    """The properties that were stated."""
    return {k: v for k, v in values.items() if v is not None}


@dataclass
class Evidence:
    """Where a device model was compared with manufacturer data, for one exact part. checked: the claims
    (pads, electrical, mechanical) actually compared with source; open: {claim: pads or property names of a
    checked claim that are still unresolved}. Without `reviewed` nothing is verified."""

    manufacturer: str
    mpn: str
    package: str
    _: KW_ONLY
    source: str
    reviewed: str = ''
    checked: str | Iterable[str] = ()  # stored as a tuple
    lcsc: str | Iterable[str] = ()  # stored as a tuple
    open: Mapping[str, str | Iterable[str]] | None = None  # stored as {claim: tuple}
    siblings: tuple = ()  # also(): further exact parts the model is claimed for

    def __post_init__(self) -> None:
        self.checked, self.lcsc, self.siblings = _strings(self.checked), _strings(self.lcsc), tuple(self.siblings)
        self.open = {claim: _strings(items) for claim, items in (self.open or {}).items()}
        if not (self.mpn and self.source) or set(self.checked) - set(CLAIMS) or set(self.open) - set(self.checked):
            raise DesignError(
                f'Evidence {self.mpn}: needs an MPN and a source, checked claims among {CLAIMS} '
                'and open items under a checked claim only'
            )

    def also(
        self,
        mpn: str,
        *,
        source: str,
        reviewed: str,
        checked: str | Iterable[str],
        open: Mapping[str, str | Iterable[str]] | None = None,
        lcsc: str | Iterable[str] = (),
    ) -> Self:
        """The same model claimed for a second exact part (data borrowed from a sibling), with its own review state."""
        sibling = Evidence(
            self.manufacturer,
            mpn,
            self.package,
            source=source,
            reviewed=reviewed,
            checked=checked,
            open=open,
            lcsc=lcsc,
        )
        return replace(self, siblings=self.siblings + (sibling,))

    def entry(self, fitted: Mapping[str, Any]) -> Evidence | None:
        """The entry for the fitted identity: by MPN, else by LCSC code; None when the evidence is for other parts."""
        entries = (self, *self.siblings)
        return next((e for e in entries if fitted.get('mpn') == e.mpn), None) or next(
            (e for e in entries if fitted.get('lcsc') in e.lcsc), None
        )

    def pad_review(self) -> str | None:
        """The source when the whole pad map is checked (what Part.reviewed records), else None."""
        return self.source if self.reviewed and 'pads' in self.checked and not self.open.get('pads') else None

    def to_dict(self) -> Report:
        return json.loads(json.dumps(asdict(self)))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(**{**data, 'siblings': [cls.from_dict(s) for s in data.get('siblings', ())]})


@dataclass
class Device:
    """A device model: kind, {role: pad or pads} by physical pad number, properties, evidence and
    (nominal, maximum) height. The pads of one role are one terminal: they are joined inside the part."""

    kind: str
    roles: dict
    props: dict = field(default_factory=dict)
    evidence: Evidence | None = None
    height_mm: Height | None = None  # stored as (nominal, maximum)
    needs: tuple = ()  # support requirements of the part's datasheet (support.py), plain JSON

    def __post_init__(self) -> None:
        spec = KINDS.get(self.kind)
        self.roles = {str(role): _strings(pads) for role, pads in self.roles.items()}
        self.props = json.loads(json.dumps(self.props))
        if (
            spec is None
            or not self.roles
            or not all(self.roles.values())
            or (spec.roles is not None and set(self.roles) != set(spec.roles))
        ):
            raise DesignError(
                f'Device {self.kind}: unknown kind, a role without a pad, or roles {sorted(self.roles)} '
                f'that are not {sorted(spec.roles) if spec and spec.roles else "named"}'
            )
        if self.height_mm is not None:
            height = self.height_mm
            self.height_mm = tuple(height) if isinstance(height, (tuple, list)) else (height, height)
            if len(self.height_mm) != 2 or not 0 < self.height_mm[0] <= self.height_mm[1]:
                raise DesignError(f'Device {self.kind}: height_mm is (nominal, maximum)')

    def pads(self) -> list[str]:
        return sorted({pad for pads in self.roles.values() for pad in pads})

    def needing(self, *needs: Report) -> Self:
        """The same model with what its datasheet asks for around the part (support.bypass, series, pull): every
        board that fits the part is checked for them."""
        names = [need['name'] for need in (*self.needs, *needs)]
        if len(set(names)) < len(names):
            raise DesignError(f'Device {self.kind}: two needs share a name in {names}')
        return replace(self, needs=(*self.needs, *json.loads(json.dumps(needs))))

    @property
    def symmetric(self) -> bool:
        """One pad, or two single-pad terminals that may be exchanged: such a device needs no pads claim."""
        symmetric = KINDS[self.kind].symmetric
        return (
            len(self.pads()) == 1
            or all(len(pads) == 1 for pads in self.roles.values())
            and bool(symmetric(self) if callable(symmetric) else symmetric)
        )

    def members(self) -> dict[str, Device]:
        """{name: device} of an array's members, roles without the member prefix; {'': self} otherwise."""
        if self.kind != 'array':
            return {'': self}
        return {
            name: Device(
                m['kind'],
                {role[len(name) + 1 :]: pads for role, pads in self.roles.items() if role.startswith(name + '.')},
                m['props'],
                self.evidence,
                self.height_mm,
            )
            for name, m in self.props['members'].items()
        }

    def to_dict(self) -> Report:
        return dict(
            kind=self.kind,
            roles={role: list(pads) for role, pads in self.roles.items()},
            props=self.props,
            **given(
                evidence=self.evidence and self.evidence.to_dict(),
                height_mm=self.height_mm and list(self.height_mm),
                needs=list(self.needs) or None,
            ),
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            data['kind'],
            data['roles'],
            data.get('props', {}),
            Evidence.from_dict(data['evidence']) if data.get('evidence') else None,
            data.get('height_mm'),
            tuple(data.get('needs', ())),
        )


@kind('array', roles=None)
def _array(device, value):
    return []  # the graph takes the elements of device.members()


def array(
    *devices: Device,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
    **named: Device,
) -> Device:
    """Several devices in one package (dual FET, ESD array, resistor network). Members are named 1, 2, ... or by
    keyword; the role g of member 1 is the role '1.g', and REF.1 addresses that member wherever a device is named."""
    members = {**{str(i): d for i, d in enumerate(devices, 1)}, **named}
    if not members or any('.' in name or d.kind == 'array' for name, d in members.items()):
        raise DesignError('array() needs member devices, not arrays, under names without a dot')
    return Device(
        'array',
        {f'{name}.{role}': pads for name, d in members.items() for role, pads in d.roles.items()},
        dict(members={name: dict(kind=d.kind, props=d.props) for name, d in members.items()}),
        evidence,
        height_mm,
    )


def dump(devices: Mapping[str, Device]) -> dict[str, Report]:
    """{ref: device} as the JSON form kept in intent['circuit_devices']."""
    return {ref: device.to_dict() for ref, device in devices.items()}


def load(data: Mapping[str, Mapping[str, Any]]) -> dict[str, Device]:
    return {ref: Device.from_dict(item) for ref, item in data.items()}


# ---- Part 2: claim status of a model for the part fitted ----


def claim(
    ref: str,
    device: Device | None,
    fitted: Mapping[str, Any] | None,
    name: str,
    uses: str | Iterable[str] | None = None,
) -> Report:
    """Status of one claim of a device model for the part fitted at ref: {ref, claim, status: verified |
    unverified, reason}. fitted: {manufacturer, mpn, lcsc} or None. uses: the pads (or property names) a check
    relies on; None: the whole claim. Only open items among `uses` leave a checked claim unverified."""

    def result(status, reason):
        return dict(ref=ref, claim=name, status=status, reason=reason)

    if device is None:
        return result('unverified', f'{ref} has no device model')
    if name == 'pads' and device.symmetric:
        return result('verified', 'symmetric two-terminal device')
    if not _label(fitted):
        return result('unverified', f'{ref}: no fitted part declared')
    evidence = device.evidence
    if evidence is None:
        return result('unverified', f'{ref}: the device model has no evidence')
    entry = evidence.entry(fitted)
    if entry is None:
        known = ', '.join(e.mpn for e in (evidence, *evidence.siblings))
        return result(
            'unverified', f'{ref}: fitted {_label(fitted)}; evidence is for {known}: re-review {", ".join(CLAIMS)}'
        )
    if not entry.reviewed:
        return result('unverified', f'{ref}: evidence for {entry.mpn} is not reviewed')
    if name not in entry.checked:
        return result('unverified', f'{ref}: {name} not checked for {entry.mpn}')
    used = None if uses is None else set(_strings(uses))
    unresolved = [item for item in entry.open.get(name, ()) if used is None or item in used]
    if unresolved:
        return result('unverified', f'{ref} {_items(name, unresolved)}: {_OPEN[name]} open ({entry.source})')
    return result('verified', f'{entry.mpn}: {entry.reviewed}')


def review(ref: str, device: Device | None, fitted: Mapping[str, Any] | None) -> str:
    """The review state of a device model for the part fitted at ref, in words: the data the model is claimed
    from, what is still open and which claims were never checked for this part. Where no reviewed evidence
    applies to the fitted part, the reason claim() gives."""
    entry = device.evidence.entry(fitted) if device and device.evidence and fitted else None
    if entry is None or not entry.reviewed:
        return claim(ref, device, fitted, 'electrical')['reason']
    basis = (
        f'evidence: {entry.source}'
        if entry is device.evidence
        else f'the model is claimed for it from {device.evidence.mpn} data ({entry.source})'
    )
    text = f'{ref}: fitted {_label(fitted)}; {basis}.'
    if entry.open:
        text += (
            ' Open: ' + '; '.join(f'{_OPEN[name]} of {_items(name, items)}' for name, items in entry.open.items()) + '.'
        )
    unchecked = [name for name in CLAIMS if name not in entry.checked]
    return text + (f' Not checked for {entry.mpn}: {", ".join(unchecked)}.' if unchecked else '')


def _label(fitted):
    """'NFET-1 (C1234)' of a fitted identity; '' when none is declared."""
    codes = [fitted[k] for k in ('mpn', 'lcsc') if fitted.get(k)] if fitted else []
    return codes[0] + (f' ({codes[1]})' if len(codes) > 1 else '') if codes else ''


def _items(name, items):
    return f'pad{"s" if len(items) > 1 else ""} {", ".join(items)}' if name == 'pads' else ', '.join(items)


# ---- Part 3: behaviours: a device property that depends on operating conditions ----
#
# Conditions are named quantities a mode states, m.condition(temperature_c=45, light_lux=200); the vocabulary is
# open. A condition a mode does not state takes its nominal (NOMINAL: temperature_c 25 degrees C); one without a
# nominal has to be stated. Any property of a device model (ohms, vf, rds_on, leak_ua, vref, a port limit, ...) may
# be a behaviour in place of a number.
#
# A behaviour is plain data in the device's props, {behaviour: helper name, depends, basis, source, valid, **params},
# so devices stay JSON. Helpers are registered by name (spec.behaviour_helper) as `(spec, conditions) -> (low,
# nominal, high)`; an arbitrary function is sampled when it is declared, over the points given, into a table
# (behaviour(fn, ...)): no callable is ever serialised. Every graph element carries its properties at the nominal
# conditions (static contracts see those) and the behaviours themselves under value['behaviours']; the DC solver
# resolves them at the conditions of each mode. Tolerances: the low and high of ohms are corners of the solver,
# those of vf, body_vf, vbe and vgs_th become their (min, max); any other property takes its nominal, leak_ua its
# highest.

NOMINAL = {'temperature_c': 25.0}
RANGES = ('vf', 'body_vf', 'vbe', 'vgs_th')
KELVIN = 273.15


class Unknown(ValueError):
    """Why a behaviour has no value at the conditions: a condition not stated, or outside the range it is valid in."""


def beta(
    r25: float,
    b: float,
    *,
    tol: float = 0.0,
    b_tol: float = 0.0,
    t0: float = 25.0,
    valid: tuple[float, float] = (-40, 125),
    source: str | None = None,
) -> Report:
    """An NTC's resistance from its B value: r25 exp(b (1/T - 1/T0)); tol: of r25, b_tol: of b, both relative. A
    B-value estimate: weaker than the datasheet's R-T table (table)."""
    return _spec(
        'beta',
        'temperature_c',
        'B-value estimate',
        source,
        {'temperature_c': valid},
        r25=r25,
        b=b,
        tol=tol,
        b_tol=b_tol,
        t0=t0,
    )


def table(
    points: Mapping[float, float | Sequence[float]],
    *,
    depends: str = 'temperature_c',
    interp: str = 'log',
    tol: float = 0.0,
    basis: str = 'datasheet table',
    source: str | None = None,
) -> Report:
    """Values at points of one condition, {x: value or (min, nominal, max)}, from a datasheet: interpolated between
    points (interp 'log': log(value) linear in 1/T for temperature_c, else in x; 'linear'), never extrapolated."""
    rows = sorted((float(x), list(v) if isinstance(v, (tuple, list)) else v) for x, v in points.items())
    if len(rows) < 2 or interp not in ('log', 'linear') or any(isinstance(v, list) and len(v) != 3 for _, v in rows):
        raise DesignError(
            "table needs two points or more, each a value or (min, nominal, max), and interp 'log' or 'linear'"
        )
    return _spec(
        'table', depends, basis, source, {depends: (rows[0][0], rows[-1][0])}, points=rows, interp=interp, tol=tol
    )


def tempco(
    nominal: float,
    ppm_per_c: float,
    *,
    t0: float = 25.0,
    tol: float = 0.0,
    valid: tuple[float, float] | None = None,
    source: str | None = None,
) -> Report:
    """nominal (1 + ppm_per_c 1e-6 (T - t0)): a temperature coefficient; tol relative."""
    return _spec(
        'tempco',
        'temperature_c',
        'temperature coefficient',
        source,
        valid and {'temperature_c': valid},
        nominal=nominal,
        ppm=ppm_per_c,
        t0=t0,
        tol=tol,
    )


def linear(
    at: float,
    slope: float,
    *,
    depends: str = 'temperature_c',
    x0: float | None = None,
    spread: float = 0.0,
    valid: tuple[float, float] | None = None,
    source: str | None = None,
) -> Report:
    """at + slope (x - x0) of one condition (x0 default: its nominal); spread: the absolute tolerance either way."""
    return _spec(
        'linear', depends, 'linear model', source, valid and {depends: valid}, at=at, slope=slope, x0=x0, spread=spread
    )


def behaviour(
    fn: Callable[[float], float | Sequence[float]],
    *,
    depends: str,
    at: Sequence[float],
    source: str | None = None,
    interp: str = 'linear',
    basis: str | None = None,
) -> Report:
    """Any function of one condition, sampled now at the points `at` into a table: fn(x) -> value or (min, nominal,
    max). The table, not the function, is stored and serialised; it is valid between the first and last point."""
    return table(
        {x: fn(x) for x in at},
        depends=depends,
        interp=interp,
        source=source,
        basis=basis or f'function sampled at {len(at)} points',
    )


def _spec(name, depends, basis, source, valid, **params):
    depends = [depends] if isinstance(depends, str) else list(depends)
    return dict(
        behaviour=name,
        depends=depends,
        basis=basis,
        source=source,
        valid={k: list(v) for k, v in (valid or {}).items()},
        **params,
    )


def described(spec: Mapping[str, Any]) -> str:
    """'B-value estimate (NTC-1 datasheet p.2)'."""
    return spec['basis'] + (f' ({spec["source"]})' if spec.get('source') else '')


def is_behaviour(value: object) -> bool:
    return isinstance(value, dict) and 'behaviour' in value


# ---- Part 4: behaviours at given conditions ----


def at(spec: Mapping[str, Any], conditions: Mapping[str, float]) -> tuple[float, float, float]:
    """(low, nominal, high) of a behaviour at the conditions ({name: value}, nominals filled in); Unknown with the
    reason where it has none."""
    for name in spec['depends']:
        if name not in conditions:
            raise Unknown(f'{name} is not stated: state m.condition({name}=...)')
        low, high = spec['valid'].get(name, (-math.inf, math.inf))
        if not low <= conditions[name] <= high:
            raise Unknown(f'{described(spec)} is valid for {name} {low:g}..{high:g}, not {conditions[name]:g}')
    helper = BEHAVIOURS.get(spec['behaviour'])
    if helper is None:
        raise Unknown(f'behaviour {spec["behaviour"]} is not known to this PCBDC')
    return helper(spec, conditions)


def resolve(
    value: dict[str, Any], conditions: Mapping[str, float]
) -> tuple[dict[str, Any], dict[str, tuple[float, float, float]], dict[str, str]]:
    """An element's value with its behaviours (value['behaviours'], else those among its properties) at the
    conditions: (value, spreads {property: (low, nominal, high)}, unknown {property: reason})."""
    specs = value.get('behaviours') or {k: v for k, v in value.items() if is_behaviour(v)}
    if not specs:
        return value, {}, {}
    resolved, spreads, unknown = dict(value, behaviours=specs), {}, {}
    for name, spec in specs.items():
        try:
            low, nominal, high = spreads[name] = at(spec, {**NOMINAL, **conditions})
        except Unknown as reason:
            resolved[name], unknown[name] = None, str(reason)
            continue
        resolved[name] = [low, high] if name in RANGES else high if name == 'leak_ua' else nominal
    return resolved, spreads, unknown


@behaviour_helper('beta')
def _beta(spec, conditions):
    x = 1 / (conditions['temperature_c'] + KELVIN) - 1 / (spec['t0'] + KELVIN)
    ends = [
        r * math.exp(b * x)
        for r in (spec['r25'] * (1 - spec['tol']), spec['r25'] * (1 + spec['tol']))
        for b in (spec['b'] * (1 - spec['b_tol']), spec['b'] * (1 + spec['b_tol']))
    ]
    return min(ends), spec['r25'] * math.exp(spec['b'] * x), max(ends)


@behaviour_helper('table')
def _table(spec, conditions):
    name, rows, tol = spec['depends'][0], spec['points'], spec['tol']
    x = conditions[name]
    k = min(sum(p <= x for p, _ in rows) - 1, len(rows) - 2)
    (x0, v0), (x1, v1) = rows[k], rows[k + 1]
    three = lambda v: v if isinstance(v, list) else [v * (1 - tol), v, v * (1 + tol)]
    if spec['interp'] == 'linear':
        return tuple(a + (x - x0) / (x1 - x0) * (b - a) for a, b in zip(three(v0), three(v1)))
    scale = (lambda t: 1 / (t + KELVIN)) if name == 'temperature_c' else (lambda t: t)
    f = (scale(x) - scale(x0)) / (scale(x1) - scale(x0))
    return tuple(math.exp(math.log(a) + f * (math.log(b) - math.log(a))) for a, b in zip(three(v0), three(v1)))


@behaviour_helper('tempco')
def _tempco(spec, conditions):
    nominal = spec['nominal'] * (1 + spec['ppm'] * 1e-6 * (conditions['temperature_c'] - spec['t0']))
    return nominal * (1 - spec['tol']), nominal, nominal * (1 + spec['tol'])


@behaviour_helper('linear')
def _linear(spec, conditions):
    name = spec['depends'][0]
    origin = spec['x0'] if spec['x0'] is not None else NOMINAL.get(name)
    if origin is None:
        raise Unknown(f'linear behaviour of {name} needs x0=: {name} has no nominal')
    nominal = spec['at'] + spec['slope'] * (conditions[name] - origin)
    return nominal - spec['spread'], nominal, nominal + spec['spread']
