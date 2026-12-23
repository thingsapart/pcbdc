# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Device kinds: the constructors a board or a part library describes its parts with, and what each kind
contributes to the conduction graph.

A constructor returns a Device (devices.py): its roles by pad number and only the properties the caller states.
Every constructor takes evidence= (an Evidence for the exact part) and height_mm= (nominal, maximum). pcbdc.circuit
re-exports them all:

    from pcbdc.circuit import Evidence, connector, diode, ic, nmos, port, resistor

    nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.5), vgs_on=4.5, rds_on=0.05, evidence=EV_NFET)
    diode(a=2, k=1, style='schottky', vf=(0.25, 0.45))
    ic(dict(vdd=port(8, 'supply'), gnd=port(4, 'ground'), en=port(3, 'input', supply='vdd', vih=1.2, vil=0.4)))
    connector((1, 2, 3, 4))                                  # one contact per pad; a test point is connector((1,))
    resistor()                                               # pads 1 and 2; ohms from the value of the part ('22k')

A kind is registered with `@kind(name, roles=, symmetric=)` on the function that gives its elements, `(device, part
value) -> [(R | C | D | SW | PORT, role a, role b, value, tags, control)]`: an R conducts both ways, a C not at DC,
a D from a to b, a SW while it is on, a PORT ends a path. The graph turns roles into pads and nodes. A hardware
project adds a kind of its own the same way, from its own module (spec.py).

Parts
  1. Passive two-terminal parts: resistor, thermistor, link, capacitor, switch
  2. Semiconductors: diode, mosfet (nmos, pmos), bjt
  3. Parts described by their pins: port, ic, connector
  4. Parts read in a sequence: shift_register, encoder
  5. Parts with a number of their own: regulator, linear_supply, switching_supply, charger (and the battery facts
     it is checked against), crystal, tvs
  6. Configured after assembly: jumper, land
  7. The elements each kind contributes (the registered kinds)
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pcbdc.annotations import parse_ohms
from pcbdc.board import DesignError
from pcbdc.circuit.devices import Device, given
from pcbdc.circuit.devices import beta as b_value
from pcbdc.circuit.devices import table as rt_table
from pcbdc.circuit.spec import KINDS, kind
from pcbdc.functions import parse_farads

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.circuit.devices import Evidence, Height, Pads, Range

__all__ = [
    *('resistor', 'thermistor', 'link', 'capacitor', 'switch'),
    *('diode', 'mosfet', 'nmos', 'pmos', 'bjt'),
    *('port', 'ic', 'with_limits', 'connector'),
    *('shift_register', 'encoder'),
    *('regulator', 'linear_supply', 'switching_supply', 'charger', 'battery', 'crystal', 'tvs'),
    *('jumper', 'land'),
]


# ---- Part 1: passive two-terminal parts without polarity of their own ----


def resistor(
    a: Pads = '1',
    b: Pads = '2',
    *,
    ohms: float | Report | None = None,
    tol: float | None = None,
    i_max: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """ohms defaults to the value of the part it is fitted as ('22k')."""
    return Device('resistor', dict(a=a, b=b), given(ohms=ohms, tol=tol, i_max=i_max), evidence, height_mm)


def thermistor(
    a: Pads = '1',
    b: Pads = '2',
    *,
    r25: float | None = None,
    beta: float | None = None,
    beta_tol: float = 0.0,
    table: Mapping[float, float | Sequence[float]] | None = None,
    tol: float = 0.0,
    source: str | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """An NTC or PTC thermistor: a resistor whose ohms is a behaviour of temperature_c, from the datasheet's R-T
    table= {°C: ohms or (min, nominal, max)}, else from r25 and beta (a B-value estimate); tol: relative, of r25 or of
    the table values given as one number; source: where the curve is from."""
    if table is None and (r25 is None or beta is None):
        raise DesignError('thermistor needs table= or r25= and beta=')
    ohms = (
        rt_table(table, tol=tol, source=source) if table else b_value(r25, beta, tol=tol, b_tol=beta_tol, source=source)
    )
    return resistor(a, b, ohms=ohms, evidence=evidence, height_mm=height_mm)


def link(
    a: Pads = '1',
    b: Pads = '2',
    *,
    ohms: float | Report | None = None,
    tol: float | None = None,
    i_max: float | None = None,
    henries: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """Inductor, ferrite, fuse, 0R or net tie: conducts like a resistor; ohms unknown unless stated. henries: its
    inductance, for simulation (pcbdc.sim), where it is in series with ohms."""
    return Device('link', dict(a=a, b=b), given(ohms=ohms, tol=tol, i_max=i_max, henries=henries), evidence, height_mm)


def capacitor(
    a: Pads = '1',
    b: Pads = '2',
    *,
    farads: float | Report | None = None,
    v_rated: float | None = None,
    polarised: bool = False,
    tol: float | None = None,
    derating: float | None = None,
    esr_ohms: float | None = None,
    esl_henries: float | None = None,
    srf_hz: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """farads defaults to the value of the part ('100nF'). polarised: a is the + pad. For simulation corners
    (pcbdc.sim): tol, the relative tolerance of farads; derating, the share of farads lost at the bias and
    temperature of use (0.4 for an X5R part near its rated voltage, from the maker's DC-bias curve). Parasitics,
    from the maker's impedance curve or model: esr_ohms, the equivalent series resistance; esl_henries, the
    equivalent series inductance, or srf_hz, the self-resonant frequency it follows from (1 / ((2 pi srf)^2 C) at
    the nominal farads). They are written into SPICE decks in series with the capacitance; without them the
    capacitor is ideal."""
    for name, share in (('tol', tol), ('derating', derating)):
        if share is not None and not 0 <= share < 1:
            raise DesignError(f'capacitor {name} is a share between 0 and 1, not {share!r}')
    if esl_henries is not None and srf_hz is not None:
        raise DesignError('capacitor: give esl_henries= or srf_hz=, not both')
    for name, number in (('esr_ohms', esr_ohms), ('esl_henries', esl_henries), ('srf_hz', srf_hz)):
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or number < 0
        ):
            raise DesignError(f'capacitor {name} is a finite number of at least 0, not {number!r}')
    if srf_hz is not None and not srf_hz > 0:
        raise DesignError('capacitor srf_hz is a frequency above 0 Hz')
    return Device(
        'capacitor',
        dict(a=a, b=b),
        given(
            farads=farads,
            v_rated=v_rated,
            polarised=polarised or None,
            tol=tol,
            derating=derating,
            esr_ohms=esr_ohms,
            esl_henries=esl_henries,
            srf_hz=srf_hz,
        ),
        evidence,
        height_mm,
    )


def switch(
    a: Pads = '1',
    b: Pads = '2',
    *,
    default: str = 'open',
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """One pole of a manual switch (several poles: array). default: its state when nobody acts."""
    if default not in ('open', 'closed'):
        raise DesignError('switch default is open or closed')
    return Device('switch', dict(a=a, b=b), dict(default=default), evidence, height_mm)


def default_device(part_kind: str | None, pads: Sequence[str]) -> Device | None:
    """The symmetric device of a two-pad Part whose kind is resistor, capacitor, inductor, ferrite or fuse;
    None for anything else: no device is inferred from a reference, a value or a footprint."""
    make = dict(resistor=resistor, capacitor=capacitor, inductor=link, ferrite=link, fuse=link).get(part_kind)
    return make(*pads) if make and len(pads) == 2 else None


# ---- Part 2: semiconductors: their polarity and their control are pad facts ----

_STYLES = (None, 'schottky', 'led', 'zener', 'tvs')


def diode(
    *,
    a: Pads,
    k: Pads,
    style: str | None = None,
    vf: Range | Report | None = None,
    v_r: float | None = None,
    i_f: float | None = None,
    vz: float | None = None,
    cj: float | None = None,
    bidirectional: bool = False,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """a: anode, k: cathode. vf: (min, max). cj: junction capacitance in farads, its largest (edge times in modes).
    bidirectional (a TVS): conducts neither way below breakdown."""
    if style not in _STYLES:
        raise DesignError(f'diode style is one of {_STYLES[1:]}')
    return Device(
        'diode',
        dict(a=a, k=k),
        given(style=style, vf=vf, v_r=v_r, i_f=i_f, vz=vz, cj=cj, bidirectional=bidirectional or None),
        evidence,
        height_mm,
    )


def mosfet(
    channel: str,
    *,
    g: Pads,
    s: Pads,
    d: Pads,
    vgs_th: Range | Report | None = None,
    vgs_on: float | None = None,
    rds_on: float | Report | None = None,
    vgs_max: float | None = None,
    vds_max: float | None = None,
    id_max: float | None = None,
    body_vf: Range | Report | None = None,
    ciss: float | None = None,
    coss: float | None = None,
    qg: tuple[float, float] | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """channel: 'n' or 'p'. vgs_th: (min, max) magnitude; vgs_on: the gate drive rds_on is stated at. For edge times
    in modes: ciss, coss in farads (their largest; both contain crss, the gate-drain part), qg: (coulombs, at volts),
    the total gate charge, Miller plateau included, at a gate drive."""
    if channel not in ('n', 'p'):
        raise DesignError("mosfet channel is 'n' or 'p'")
    return Device(
        channel + 'mos',
        dict(g=g, s=s, d=d),
        given(
            vgs_th=vgs_th,
            vgs_on=vgs_on,
            rds_on=rds_on,
            vgs_max=vgs_max,
            vds_max=vds_max,
            id_max=id_max,
            body_vf=body_vf,
            ciss=ciss,
            coss=coss,
            qg=qg,
        ),
        evidence,
        height_mm,
    )


def nmos(**fields: Any) -> Device:
    return mosfet('n', **fields)


def pmos(**fields: Any) -> Device:
    return mosfet('p', **fields)


def bjt(
    polarity: str = 'npn',
    *,
    b: Pads,
    c: Pads,
    e: Pads,
    vbe: Range | Report | None = None,
    hfe_min: float | None = None,
    vce_sat: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    if polarity not in ('npn', 'pnp'):
        raise DesignError('bjt polarity is npn or pnp')
    return Device(polarity, dict(b=b, c=c, e=e), given(vbe=vbe, hfe_min=hfe_min, vce_sat=vce_sat), evidence, height_mm)


# ---- Part 3: parts described by their pins: integrated circuits with typed ports, and connectors ----

CHARACTERS = ('push_pull', 'open_drain', 'input', 'tristate', 'supply', 'ground', 'analog', 'nc')
LIMITS = (
    'supply',
    'vih',
    'vil',
    'voh',
    'vol',
    'i_max',
    'i_short',
    'leak_ua',
    'abs_max',
    'abs_min',
    'abs_max_over_supply',
    'abs_max_unpowered',
    'clamp_ma',
    'pull',
    'default',
    'c_in',
    'thresholds',
)


def port(pads: Pads, character: str, **limits: Any) -> Report:
    """One port of an ic: its pad or pads, its character and its limits. supply: the supply port its levels
    refer to; voh, vol: (volts, at amps), the weakest drive; i_short: the largest current it delivers into a
    short (amps), the strongest drive; pull: an internal pull ('up' or 'down', ohms); default: its state out of
    reset; c_in: its pin capacitance in farads (edge times in modes); thresholds: {name: share of its supply} of a
    ratiometric comparator input (a charger's TS pin: cold, warm, hot), each a number or (min, max) or (min, typ, max).
    What the pin survives, from the absolute maximum table and its footnotes: abs_max (volts, while the part is powered);
    abs_min (volts, negative); abs_max_over_supply (volts above its own supply: 0.5 for 'VDD + 0.5 V'); abs_max_unpowered
    (volts while its supply is off, where the datasheet states one); clamp_ma (the current its clamp diodes may carry
    continuously, where stated). Scenarios (scenarios.py) compare all of them with what the outside does."""
    if character not in CHARACTERS or set(limits) - set(LIMITS):
        raise DesignError(f'port: character is one of {CHARACTERS}, limits are among {LIMITS}')
    return dict(pads=pads, character=character, **limits)


def ic(
    ports: Mapping[str, Report],
    *,
    passes: Iterable[Mapping[str, Any]] = (),
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """ports: {name: port(...)}. passes: internal paths between two ports, each dict(a=, b=, ohms=None) for one
    that always conducts or dict(a=, b=, control=, active='high', ohms=None) for a switch the control port
    closes at that level."""
    passes = [dict(p) for p in passes]
    for p in passes:
        if (
            set(p) - {'a', 'b', 'control', 'active', 'ohms'}
            or p.get('active', 'high') not in ('high', 'low')
            or not ({p.get('a'), p.get('b'), p.get('control') or p.get('a')} <= set(ports))
        ):
            raise DesignError(f'ic passes: {p} needs known ports a, b (and control) and active high or low')
    return Device(
        'ic',
        {name: p['pads'] for name, p in ports.items()},
        dict(
            ports={name: {k: v for k, v in p.items() if k != 'pads'} for name, p in ports.items()},
            **given(passes=passes or None),
        ),
        evidence,
        height_mm,
    )


def with_limits(device: Device, limits: Mapping[str, Mapping[str, Any]]) -> Device:
    """The device with limits added to its ports, {port: {limit: value}}: for a library part, or a regulator whose
    constructor takes no limits. They need the same evidence as the rest of the model."""
    ports = device.props.get('ports') or {}
    for name, added in limits.items():
        if name not in ports or set(added) - set(LIMITS):
            raise DesignError(
                f'with_limits: {name} is one of {", ".join(ports) or "no port"}, limits are among {LIMITS}'
            )
    changed = {name: {**p, **limits.get(name, {})} for name, p in ports.items()}
    return replace(device, props={**device.props, 'ports': changed})


def connector(
    contacts: Iterable[str | int] | Mapping[str, Pads],
    *,
    order: Iterable[str | int] | None = None,
    contact_side: str | None = None,
    rated_a: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """contacts: the pads, each its own contact named by its number, or {contact: pad or pads} (a shell).
    order: the contacts along the mating axis from one end to the other (default: as given), from which a
    system decides which contact faces which when an instance is rotated or mirrored. contact_side: the face
    the contacts are on (FFC: 'top' or 'bottom')."""
    roles = dict(contacts) if isinstance(contacts, dict) else {str(pad): pad for pad in contacts}
    order = [str(c) for c in (roles if order is None else order)]
    if len(set(order)) != len(order) or set(order) - set(map(str, roles)):
        raise DesignError('connector order names each contact at most once')
    return Device(
        'connector', roles, given(order=order, contact_side=contact_side, rated_a=rated_a), evidence, height_mm
    )


# ---- Part 4: parts whose pins are read in a sequence ----
# Control maps (system.py) take the bit order and the phase pins from these models.

_PINS = dict(q='push_pull', ser='input', clk='input', load='input', vcc='supply', gnd='ground')


def shift_register(
    inputs: Mapping[str, Pads],
    *,
    q: Pads | Report,
    ser: Pads | Report | None = None,
    clk: Pads | Report | None = None,
    load: Pads | Report | None = None,
    vcc: Pads | Report | None = None,
    gnd: Pads | Report | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """A parallel-in, serial-out shift register. inputs: {name: pad} in the order the inputs appear at the serial
    output q: the first right after the load, each further one a clock later (74HC165: H, G, ... A). After the
    last one q shows what was clocked into the serial input ser: the registers of a chain follow each other.
    Each of q, ser, clk, load, vcc, gnd is a pad (or pads) of the usual character, or a port(...) as for ic with
    its character and limits (q=port(9, 'push_pull', voh=(4.4, 0.004), supply='vcc')), so modes and the logic
    contracts read the register like an ic."""
    pins = {
        name: p if isinstance(p, dict) else port(p, _PINS[name])
        for name, p in given(q=q, ser=ser, clk=clk, load=load, vcc=vcc, gnd=gnd).items()
    }
    ports = {**{str(name): port(pad, 'input') for name, pad in inputs.items()}, **pins}
    if (
        not inputs
        or len(ports) != len(inputs) + len(pins)
        or any(not {'pads', 'character'} <= set(p) for p in pins.values())
    ):
        raise DesignError(
            f'shift_register needs inputs named unlike its pins {", ".join(_PINS)}, each pin a pad or a port(...)'
        )
    return Device(
        'shift_register',
        {name: p['pads'] for name, p in ports.items()},
        dict(
            sequence=[str(name) for name in inputs],
            ports={name: {k: v for k, v in p.items() if k != 'pads'} for name, p in ports.items()},
        ),
        evidence,
        height_mm,
    )


def encoder(
    a: Pads,
    b: Pads,
    c: Pads,
    *,
    push: Sequence[Pads] | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """A rotary encoder: phase contacts a and b against the common c; push: the two pads of its switch."""
    if push is not None and len(push) != 2:
        raise DesignError('encoder push is the two pads of the switch')
    return Device(
        'encoder', dict(a=a, b=b, c=c, **(dict(s1=push[0], s2=push[1]) if push else {})), {}, evidence, height_mm
    )


# ---- Part 5: parts whose contract is a number of their own ----
# A regulator's reference, a linear or switching supply's stated bounds, a charger's programming and the limits of
# the pack it charges, a crystal's load, a suppressor's voltages.


def regulator(
    ports: Mapping[str, Report],
    *,
    feedback: str,
    vref: float | Report | None = None,
    passes: Iterable[Mapping[str, Any]] = (),
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """An ic that holds its `feedback` port at vref volts (nominal): ports and passes as for ic. The output it
    regulates is set by the divider a board puts on that port (contract feedback_voltage)."""
    base = ic(ports, passes=passes)
    if feedback not in ports:
        raise DesignError(f'regulator: feedback names one of its ports, not {feedback}')
    return Device('regulator', base.roles, dict(base.props, feedback=feedback, **given(vref=vref)), evidence, height_mm)


def linear_supply(
    *,
    vin: Pads,
    out: Pads,
    gnd: Pads,
    en: Pads | None = None,
    output_v: float,
    tolerance: float,
    dropout_max_v: float | None = None,
    current_max_a: float | None = None,
    dissipation_max_w: float | None = None,
    quiescent_max_a: float | None = None,
    input_max_v: float | None = None,
    enable_on_v: float | None = None,
    enable_off_v: float | None = None,
    enable_leak_ua: float | None = None,
    enable_pulldown_ohms: float | None = None,
    body_diode: bool | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """Fixed-output LDO model. Bounds apply only to the conditions cited in evidence.

    A typical dropout or package absolute maximum is not a guaranteed operating
    bound. Omit it when unsupported; linear_supply_range then stays unverified.
    body_diode: whether current gets from out back to vin when out is the higher of
    the two, through the pass transistor's body diode: True, or False where the
    datasheet states reverse-current blocking. Not stated: a no_path that this
    could decide stays unverified (Graph.blocks).
    enable_on_v, enable_off_v: the guaranteed enable thresholds (EN at or above
    enable_on_v: on; at or below enable_off_v: off); they become the en port's
    vih and vil, which m.expect.enabled checks in a mode. enable_leak_ua: the
    largest EN input current in microamps; enable_pulldown_ohms: an internal EN
    pull-down; either lets a mode solve an EN held by resistors.
    """
    values = dict(
        output_v=output_v,
        tolerance=tolerance,
        dropout_max_v=dropout_max_v,
        current_max_a=current_max_a,
        dissipation_max_w=dissipation_max_w,
        quiescent_max_a=quiescent_max_a,
        input_max_v=input_max_v,
    )
    for name, value in values.items():
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
        ):
            raise DesignError(f'linear_supply: {name} must be finite and non-negative')
    if output_v <= 0 or not 0 <= tolerance < 1:
        raise DesignError('linear_supply: positive output_v and tolerance in [0, 1) required')
    ports = dict(vin=port(vin, 'supply'), out=port(out, 'supply'), gnd=port(gnd, 'ground'))
    if en is not None:
        ports['en'] = port(
            en, 'input', **_enable('linear_supply', enable_on_v, enable_off_v, enable_leak_ua, enable_pulldown_ohms)
        )
    elif {enable_on_v, enable_off_v, enable_leak_ua, enable_pulldown_ohms} != {None}:
        raise DesignError('linear_supply: enable thresholds and input current need the en= pad')
    _stated_bool('linear_supply', body_diode)
    base = ic(ports)
    props = dict(base.props, **given(**values, body_diode=body_diode))
    return Device('linear_supply', base.roles, props, evidence, height_mm)


def _stated_bool(owner, body_diode):
    if body_diode not in (None, True, False):
        raise DesignError(f'{owner}: body_diode is True (it conducts), False (the datasheet states it blocks) or None')


def _number(owner, name, value, positive=False):
    """A stated bound: a finite number, at least 0 (above 0 when positive); None stays None."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise DesignError(f'{owner}: {name} must be finite and non-negative, not {value!r}')
    if positive and value == 0:
        raise DesignError(f'{owner}: {name} must be above 0')
    return value


def _enable(owner, on_v, off_v, leak_ua=None, pulldown_ohms=None):
    """The en port limits from the guaranteed thresholds, vih (on at or above) and vil (off at or below), and
    what EN draws: leak_ua (its largest input current) and pull (an internal pull-down), which let a mode solve an
    EN held by resistors."""
    on_v, off_v = _number(owner, 'enable_on_v', on_v), _number(owner, 'enable_off_v', off_v)
    if on_v is not None and off_v is not None and off_v > on_v:
        raise DesignError(f'{owner}: enable_off_v {off_v} lies above enable_on_v {on_v}')
    leak = _number(owner, 'enable_leak_ua', leak_ua)
    pull = _number(owner, 'enable_pulldown_ohms', pulldown_ohms, positive=True)
    if pull is not None and leak is None:
        leak = 0.0  # the stated pull-down is what EN draws
    return given(vih=on_v, vil=off_v, leak_ua=leak, pull=None if pull is None else ('down', pull))


TOPOLOGIES = ('buck', 'boost', 'buck-boost')


def switching_supply(
    *,
    topology: str,
    vin: Pads,
    gnd: Pads,
    sw: Pads,
    out: Pads | None = None,
    fb: Pads | None = None,
    en: Pads | None = None,
    vref_v: float | None = None,
    vref_tol: float | None = None,
    output_v: float | None = None,
    tolerance: float | None = None,
    input_min_v: float | None = None,
    input_max_v: float | None = None,
    output_min_v: float | None = None,
    output_max_v: float | None = None,
    current_max_a: float | None = None,
    headroom_v: float | None = None,
    frequency_hz: Range | None = None,
    on_time_min_s: float | None = None,
    off_time_min_s: float | None = None,
    duty_max: float | None = None,
    enable_on_v: float | None = None,
    enable_off_v: float | None = None,
    enable_leak_ua: float | None = None,
    enable_pulldown_ohms: float | None = None,
    uvlo_max_v: float | None = None,
    body_diode: bool | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """A switching regulator (contract switching_supply_range). topology: buck, boost or buck-boost. Pads: vin,
    gnd, sw (the switch node or nodes), out (where the part senses or delivers its output, if it has such a pad),
    fb (the feedback pin of an adjustable part), en. Output: an adjustable part states fb, vref_v and vref_tol
    (the relative tolerance of its reference over the conditions cited); a fixed one output_v and tolerance.
    Datasheet bounds, each omitted when the datasheet does not guarantee it: input_min_v, input_max_v (operating
    input range); output_min_v, output_max_v (adjustable output range); current_max_a (guaranteed output
    current, not a switch current limit); headroom_v (a buck: the least input above its output it needs, at the
    load); frequency_hz (min, max); on_time_min_s, off_time_min_s, duty_max; enable_on_v, enable_off_v (EN
    thresholds: on at or above, off at or below; the en port's vih and vil); enable_leak_ua (the largest EN input
    current, microamps) or enable_pulldown_ohms (an internal EN pull-down), which let a mode solve an EN held by
    resistors; uvlo_max_v (the highest rising under-voltage lockout threshold). body_diode: whether the power stage
    conducts when it does not switch, through the body diode of its high-side transistor: from sw to vin in a buck
    (an output held up by another source feeds the input through the inductor), from sw to out in a boost (the
    input feeds the output), both in a buck-boost. True, or False where the datasheet states that it blocks
    (reverse blocking, load disconnect). Not stated: a no_path that this could decide stays unverified
    (Graph.blocks). No loop, ripple or thermal behaviour is implied by this model."""
    owner = 'switching_supply'
    if topology not in TOPOLOGIES:
        raise DesignError(f'{owner}: topology is one of {", ".join(TOPOLOGIES)}, not {topology!r}')
    adjustable, fixed = (vref_v, vref_tol, fb), (output_v, tolerance)
    if all(v is not None for v in adjustable) == all(v is not None for v in fixed) or (
        any(v is not None for v in adjustable) and any(v is not None for v in fixed)
    ):
        raise DesignError(f'{owner}: give fb=, vref_v= and vref_tol= (adjustable) or output_v= and tolerance= (fixed)')
    for name, share in (('vref_tol', vref_tol), ('tolerance', tolerance), ('duty_max', duty_max)):
        if share is not None and not (isinstance(share, (int, float)) and 0 <= share < 1 + (name == 'duty_max')):
            raise DesignError(f'{owner}: {name} is a share between 0 and 1, not {share!r}')
    values = dict(
        vref_v=_number(owner, 'vref_v', vref_v, positive=True),
        output_v=_number(owner, 'output_v', output_v, positive=True),
        input_min_v=_number(owner, 'input_min_v', input_min_v),
        input_max_v=_number(owner, 'input_max_v', input_max_v),
        output_min_v=_number(owner, 'output_min_v', output_min_v),
        output_max_v=_number(owner, 'output_max_v', output_max_v),
        current_max_a=_number(owner, 'current_max_a', current_max_a),
        headroom_v=_number(owner, 'headroom_v', headroom_v),
        on_time_min_s=_number(owner, 'on_time_min_s', on_time_min_s),
        off_time_min_s=_number(owner, 'off_time_min_s', off_time_min_s),
        uvlo_max_v=_number(owner, 'uvlo_max_v', uvlo_max_v),
    )
    if frequency_hz is not None:
        low, high = (_number(owner, 'frequency_hz', f, positive=True) for f in frequency_hz)
        if low > high:
            raise DesignError(f'{owner}: frequency_hz is (min, max)')
        frequency_hz = [low, high]
    for low, high in (('input_min_v', 'input_max_v'), ('output_min_v', 'output_max_v')):
        if values[low] is not None and values[high] is not None and values[low] > values[high]:
            raise DesignError(f'{owner}: {low} lies above {high}')
    ports = dict(vin=port(vin, 'supply'), gnd=port(gnd, 'ground'), sw=port(sw, 'analog'))
    if out is not None:
        ports['out'] = port(out, 'supply')
    if fb is not None:
        ports['fb'] = port(fb, 'analog')
    if en is not None:
        ports['en'] = port(
            en, 'input', **_enable(owner, enable_on_v, enable_off_v, enable_leak_ua, enable_pulldown_ohms)
        )
    elif {enable_on_v, enable_off_v, enable_leak_ua, enable_pulldown_ohms} != {None}:
        raise DesignError(f'{owner}: enable thresholds and input current need the en= pad')
    _stated_bool(owner, body_diode)
    base = ic(ports)
    props = dict(
        base.props,
        topology=topology,
        **given(**values, vref_tol=vref_tol, tolerance=tolerance, duty_max=duty_max, frequency_hz=frequency_hz,
                body_diode=body_diode),
    )  # fmt: skip
    return Device('switching_supply', base.roles, props, evidence, height_mm)


PROGRAMMING = ('resistor', 'registers')


def charger(
    *,
    vin: Pads,
    bat: Pads,
    gnd: Pads,
    prog: Pads | None = None,
    ts: Pads | None = None,
    stat: Pads | None = None,
    en: Pads | None = None,
    programmed: str = 'resistor',
    prog_k: float | None = None,
    prog_tol: float | None = None,
    regulation_v: float | None = None,
    regulation_tol: float | None = None,
    ts_thresholds: Mapping[str, Any] | None = None,
    ts_reference: str | None = None,
    default_current_a: float | None = None,
    enable_on_v: float | None = None,
    enable_off_v: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """A battery charger (contract charge_limits). Pads: vin (its supply), bat, gnd, prog (the programming
    resistor's pad), ts (temperature sense), stat (status output), en. programmed='resistor': the charge current is
    prog_k / R (amps, with R in ohms from prog to ground: 1000 for a part whose datasheet says I = 1000 V / R),
    within the relative tolerance prog_tol; regulation_v within regulation_tol is its regulated battery voltage.
    programmed='registers': current and voltage live in registers; state their power-up defaults
    (default_current_a, regulation_v and regulation_tol) from the datasheet, or the contract stays unverified.
    ts_thresholds: {name: share of the supply its TS comparator refers to}, as port(thresholds=) takes them (cold,
    hot, ...) of the port ts_reference ('vin' or 'bat': whichever the datasheet refers them to), for the mode
    expectations that find the temperatures they trip at."""
    owner = 'charger'
    if programmed not in PROGRAMMING:
        raise DesignError(f'{owner}: programmed is one of {", ".join(PROGRAMMING)}, not {programmed!r}')
    if programmed == 'registers' and (prog_k is not None or prog_tol is not None):
        raise DesignError(f'{owner}: prog_k and prog_tol describe a resistor-programmed part')
    if programmed == 'resistor' and default_current_a is not None:
        raise DesignError(f'{owner}: default_current_a describes a register-programmed part')
    for name, share in (('prog_tol', prog_tol), ('regulation_tol', regulation_tol)):
        if share is not None and not (isinstance(share, (int, float)) and 0 <= share < 1):
            raise DesignError(f'{owner}: {name} is a share between 0 and 1, not {share!r}')
    values = dict(
        prog_k=_number(owner, 'prog_k', prog_k, positive=True),
        regulation_v=_number(owner, 'regulation_v', regulation_v, positive=True),
        default_current_a=_number(owner, 'default_current_a', default_current_a),
    )
    ports = dict(vin=port(vin, 'supply'), bat=port(bat, 'supply'), gnd=port(gnd, 'ground'))
    for name, pads, character in (('prog', prog, 'analog'), ('stat', stat, 'open_drain')):
        if pads is not None:
            ports[name] = port(pads, character)
    if ts_thresholds is not None and (ts is None or ts_reference not in ports):
        raise DesignError(f'{owner}: ts_thresholds need the ts= pad and ts_reference=, the port they are shares of')
    if ts is not None:
        ports['ts'] = port(ts, 'analog', **given(supply=ts_reference, thresholds=ts_thresholds and dict(ts_thresholds)))
    if en is not None:
        ports['en'] = port(en, 'input', **_enable(owner, enable_on_v, enable_off_v))
    base = ic(ports)
    props = dict(base.props, programmed=programmed, **given(**values, prog_tol=prog_tol, regulation_tol=regulation_tol))
    return Device('charger', base.roles, props, evidence, height_mm)


def battery(
    *,
    charge_voltage_max_v: float,
    charge_current_max_a: float,
    temperature_c: Range | None = None,
    evidence: Evidence,
) -> Report:
    """What a battery pack allows while it is charged, from its maker's data (the contract charge_limits takes it
    as pack=). Nothing about the chemistry is inferred: charge_voltage_max_v, the largest regulation voltage it
    may see; charge_current_max_a, the largest charge current; temperature_c=(min, max), the window it may be
    charged in, stated when it requires temperature-qualified charging (the charger must then sense its
    temperature). evidence: an Evidence for the pack (its own maker and part number), with 'electrical' checked."""
    owner = 'battery'
    values = dict(
        charge_voltage_max_v=_number(owner, 'charge_voltage_max_v', charge_voltage_max_v, positive=True),
        charge_current_max_a=_number(owner, 'charge_current_max_a', charge_current_max_a, positive=True),
    )
    if temperature_c is not None:
        low, high = temperature_c
        if not (isinstance(low, (int, float)) and isinstance(high, (int, float)) and low < high):
            raise DesignError(f'{owner}: temperature_c is (min, max) in degC')
        values['temperature_c'] = [low, high]
    if evidence is None or not hasattr(evidence, 'to_dict'):
        raise DesignError(f'{owner}: evidence=Evidence(...) for the pack is required')
    return dict(values, evidence=evidence.to_dict())


def crystal(
    a: Pads = '1',
    b: Pads = '2',
    *,
    c_load: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """a, b: the two crystal pads (a case pad is none of its roles). c_load: the load capacitance in farads it is
    specified at."""
    return Device('crystal', dict(a=a, b=b), given(c_load=c_load), evidence, height_mm)


def tvs(
    *,
    a: Pads,
    k: Pads,
    v_r: float | None = None,
    v_clamp: float | None = None,
    cj: float | None = None,
    bidirectional: bool = False,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """A diode of style tvs. v_r: the stand-off voltage it does not conduct at; v_clamp: the maximum voltage it
    lets the line reach at its rated pulse (contract clamp_rating); cj: its capacitance in farads, the largest."""
    return Device(
        'diode',
        dict(a=a, k=k),
        given(style='tvs', v_r=v_r, v_clamp=v_clamp, cj=cj, bidirectional=bidirectional or None),
        evidence,
        height_mm,
    )


# ---- Part 6: what a board is configured with after assembly ----
# Jumpers (solder bridges, 0 ohm links, DIP switch positions, header jumpers) and empty lands that a part may be
# soldered to by hand. Their state is set per build option (options.py).


def jumper(
    a: Pads = '1',
    b: Pads = '2',
    *,
    default: str = 'open',
    ohms: float | None = None,
    evidence: Evidence | None = None,
    height_mm: Height | None = None,
) -> Device:
    """A manual link between two pads, set once by hand: a solder bridge, a 0 ohm link, a DIP switch position, a header
    jumper. default: its state as delivered, 'open' or 'closed' (closed in copper: a bridge that has to be cut).
    Unlike a switch it is in one certain state: closed it conducts (ohms, default 0), open it is nothing. A build
    option closes or opens it."""
    if default not in ('open', 'closed'):
        raise DesignError('jumper default is open or closed')
    return Device('jumper', dict(a=a, b=b), given(default=default, ohms=ohms), evidence, height_mm)


def land(*pads: str | int, evidence: Evidence | None = None, height_mm: Height | None = None) -> Device:
    """Pads with nothing fitted on them (a footprint for a part soldered by hand, or left empty): it conducts nothing
    and needs no pads claim. A build option attaches a part to it."""
    return Device('land', {str(pad): pad for pad in pads}, {}, evidence, height_mm)


# ---- Part 7: the elements each kind contributes ----
# In the order the kinds register. That order shows in row evidence where a check accepts a device of any kind
# (the current through a part in a mode lists them), so a new kind is added at the end.

_TERMINALS = dict(a='terminal a', b='terminal b')


@kind('ic', roles=None)
def _ic(device, value):
    elements = [('PORT', name, None, dict(p), (), None) for name, p in device.props['ports'].items()]
    for p in device.props.get('passes', ()):
        control = dict(by='level', plus=p['control'], active=p.get('active', 'high')) if p.get('control') else None
        elements.append(('SW' if control else 'R', p['a'], p['b'], {'ohms': p.get('ohms')}, ('pass',), control))
    return elements


@kind('connector', roles=None)
def _connector(device, value):
    return [
        ('PORT', contact, None, dict(character='contact', **given(rated_a=device.props.get('rated_a'))), (), None)
        for contact in device.roles
    ]


def idle_paths(device: Device) -> list[tuple[str, str]]:
    """(anode role, cathode role) of each body diode in the power stage of a supply: what conducts when it does not
    switch or regulate, whether or not the model says that it does (body_diode)."""
    if device.kind == 'linear_supply':
        return [('out', 'vin')]
    if device.kind != 'switching_supply':
        return []
    topology, roles = device.props['topology'], device.roles
    ways = [('sw', 'vin')] if topology != 'boost' else []
    return ways + ([('sw', 'out')] if topology != 'buck' and 'out' in roles else [])


def _supply(device, value):
    """The ports of a supply and, where its model states that they conduct, the body diodes of its power stage."""
    diodes = idle_paths(device) if device.props.get('body_diode') else []
    return [*_ic(device, value), *(('D', a, k, {}, ('body',), None) for a, k in diodes)]


kind('regulator', roles=None)(KINDS['ic'].elements)
kind('linear_supply', roles=None)(_supply)


@kind('crystal', roles=dict(a='terminal a', b='terminal b'), symmetric=True)
def _crystal(device, value):
    return [('C', 'a', 'b', {}, (), None)]


@kind('jumper', roles=dict(a='terminal a', b='terminal b'), symmetric=True)
def _jumper(device, value):
    p = device.props
    return (
        [('R', 'a', 'b', {'ohms': p.get('ohms', 0.0)}, ('jumper',), None)]
        if p.get('state', p['default']) == 'closed'
        else []
    )


@kind('land', roles=None, symmetric=True)
def _land(device, value):
    return []


@kind('resistor', roles=_TERMINALS, symmetric=True)
def _resistor(device, value):
    return [('R', 'a', 'b', {**device.props, 'ohms': device.props.get('ohms', parse_ohms(value))}, (), None)]


@kind('link', roles=_TERMINALS, symmetric=True)
def _link(device, value):
    return [('R', 'a', 'b', {'ohms': None, **device.props}, (), None)]


@kind(
    'capacitor',
    roles=dict(a='terminal a (+)', b='terminal b'),
    symmetric=lambda device: not device.props.get('polarised'),
)
def _capacitor(device, value):
    p = device.props
    return [
        (
            'C',
            'a',
            'b',
            given(farads=p.get('farads', parse_farads(value)), v_rated=p.get('v_rated')),
            ('polarised',) if p.get('polarised') else (),
            None,
        )
    ]


@kind('switch', roles=_TERMINALS, symmetric=True)
def _switch(device, value):
    return [('SW', 'a', 'b', {}, (), dict(by='manual', default=device.props['default']))]


@kind('diode', roles=dict(a='anode', k='cathode'), symmetric=lambda device: bool(device.props.get('bidirectional')))
def _diode(device, value):
    p = device.props
    tags = tuple(t for t in (p.get('style'), 'bidirectional' if p.get('bidirectional') else None) if t)
    return [
        (
            'D',
            'a',
            'k',
            given(vf=p.get('vf'), v_r=p.get('v_r'), i_f=p.get('i_f'), vz=p.get('vz'), cj=p.get('cj')),
            tags,
            None,
        )
    ]


def _mosfet(sign):
    """Channel s-d switched by Vgs (sign +1: on when the gate is above the source) and the body diode,
    which conducts in every state: source to drain in an n-channel part, drain to source in a p-channel one."""

    def elements(device, value):
        p = device.props
        control = dict(
            by='vgs',
            plus='g',
            minus='s',
            sign=sign,
            **given(threshold=p.get('vgs_th'), on=p.get('vgs_on'), limit=p.get('vgs_max')),
        )
        return [
            (
                'SW',
                's',
                'd',
                given(
                    ohms=p.get('rds_on'),
                    v_max=p.get('vds_max'),
                    i_max=p.get('id_max'),
                    ciss=p.get('ciss'),
                    coss=p.get('coss'),
                    qg=p.get('qg'),
                ),
                (),
                control,
            ),
            ('D', *(('s', 'd') if sign > 0 else ('d', 's')), given(vf=p.get('body_vf')), ('body',), None),
        ]

    return elements


def _bjt(sign):
    """Base-emitter junction and the collector-emitter path it switches (sign +1: npn)."""

    def elements(device, value):
        p = device.props
        control = dict(by='vbe', plus='b', minus='e', sign=sign, **given(on=p.get('vbe'), gain=p.get('hfe_min')))
        return [
            ('D', *(('b', 'e') if sign > 0 else ('e', 'b')), given(vf=p.get('vbe')), ('junction',), None),
            ('SW', 'c', 'e', given(v_sat=p.get('vce_sat')), (), control),
        ]

    return elements


_FET = dict(g='gate', s='source', d='drain')
_BJT = dict(b='base', c='collector', e='emitter')
kind('nmos', roles=_FET)(_mosfet(1))
kind('pmos', roles=_FET)(_mosfet(-1))
kind('npn', roles=_BJT)(_bjt(1))
kind('pnp', roles=_BJT)(_bjt(-1))


@kind('shift_register', roles=None)
def _shift_register(device, value):  # a model written before its pins were ports knows their characters by name only
    ports = device.props.get('ports') or {role: dict(character=_PINS.get(role, 'input')) for role in device.roles}
    return [('PORT', role, None, dict(p), (), None) for role, p in ports.items()]


@kind('encoder', roles=None)
def _encoder(device, value):
    manual = dict(by='manual', default='open')
    return [
        ('SW', 'a', 'c', {}, ('phase',), manual),
        ('SW', 'b', 'c', {}, ('phase',), manual),
        *([('SW', 's1', 's2', {}, ('push',), manual)] if 's1' in device.roles else []),
    ]


kind('switching_supply', roles=None)(_supply)
kind('charger', roles=None)(KINDS['ic'].elements)
