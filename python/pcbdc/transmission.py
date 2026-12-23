# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Transmission lines on a printed circuit board: characteristic impedance, effective permittivity and delay of a
track from its cross-section, and the width that gives a target impedance.

The formulas are published closed forms, each with the range of geometry it is stated for and its accuracy. A
geometry outside that range gives a Line with valid=False and the reason, never a number to trust. Every Line also
carries low and high: the impedance range the formula's accuracy (and, under solder mask, the mask's unknown share
of the field) leaves, so a verdict can be pass, fail or "too close to call".

    from pcbdc.transmission import microstrip, stripline, coupled_microstrip, line_on, width_for, stack_of

    microstrip(0.3, h=0.2, t=0.035, er=4.4)                  # Line(z0=50.6.., er_eff=3.3.., low, high, ...)
    stripline(0.2, h1=0.3, h2=0.3, t=0.018, er=4.2)           # symmetric (or offset when h1 != h2) stripline
    coupled_microstrip(0.2, s=0.15, h=0.2, t=0.035, er=4.4)   # z0 is the differential impedance, 2 x odd mode
    stack = stack_of(Stackup(...).to_dict())                  # the cross-section data a board declares
    line_on(stack, 0, above=None, below=1, width=0.3)         # the line a 0.3 mm track on layer 0 forms
    width_for(50, stack, 0, None, 1, low=0.1)                 # the width that gives 50 ohm there, or None

All lengths are millimetres, impedances ohms. The results are static (quasi-TEM): no dispersion, no conductor or
dielectric loss, no surface roughness, so they hold for frequencies where the line is narrow compared with the
wavelength (for FR-4 boards, up to a few GHz). Like physical.py this module imports only the standard library,
because the impedance audit loads it under KiCad's own Python.

Parts
  1. The result: Line, its delay and per-length inductance and capacitance
  2. Single lines: microstrip (Hammerstad and Jensen), stripline (Wheeler, offset after Wadell)
  3. Edge-coupled pairs: coupled microstrip (Garg and Bahl), coupled stripline (Cohn)
  4. A board's cross-section: stack_of, cross_section, line_on
  5. The inverse: width_for, by bisection
  6. Helpers: complete elliptic integral, solder mask bound
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import Any, Dict, Optional

    Report = Dict[str, Any]

ETA0 = 376.730313668  # ohms, impedance of free space
C0 = 299792458.0  # m/s
EPS0 = 8.8541878128e-12  # F/m

# ---- Part 1: the result ----


class Line(NamedTuple):
    """One line: z0 (ohms; for a pair the differential impedance, twice the odd-mode one), er_eff, the range
    low..high that the formula's accuracy and the mask bound leave, the model's name, its stated accuracy
    (a fraction) and notes. valid=False: the geometry lies outside the model's range; reason says why and the
    numbers are not to be used. For a pair, modes holds the odd and even impedances and permittivities."""

    z0: float
    er_eff: float
    low: float
    high: float
    model: str
    accuracy: float
    valid: bool = True
    reason: str = ''
    notes: tuple = ()
    modes: tuple = ()  # pairs: (z_odd, z_even, er_odd, er_even)

    @property
    def delay_s_per_m(self) -> float:
        """Propagation delay per metre: sqrt(er_eff) / c."""
        return math.sqrt(self.er_eff) / C0

    @property
    def henries_per_m(self) -> float:
        """Inductance per metre of a single line, L' = Z0 / v."""
        return self.z0 * math.sqrt(self.er_eff) / C0

    @property
    def farads_per_m(self) -> float:
        """Capacitance per metre of a single line to its reference, C' = 1 / (v Z0)."""
        return math.sqrt(self.er_eff) / (C0 * self.z0)


def outside(model: str, reason: str) -> Line:
    """The Line of a geometry outside a model's range: no numbers, the reason."""
    return Line(math.nan, math.nan, math.nan, math.nan, model, math.nan, False, reason)


def _line(model, z0, er_eff, accuracy, notes=(), bounds=None, modes=()):
    low, high = bounds if bounds else (z0, z0)
    return Line(z0, er_eff, low * (1 - accuracy), high * (1 + accuracy), model, accuracy, True, '', tuple(notes), modes)


# ---- Part 2: single lines ----
#
# Microstrip: E. Hammerstad and O. Jensen, "Accurate models for microstrip computer-aided design", IEEE MTT-S
# International Microwave Symposium Digest, 1980, pp. 407-409. Stated accuracy: Z0 better than 0.03 % for
# 0.01 <= w/h <= 1000 and er_eff better than 0.2 % for 0.01 <= w/h <= 100, er <= 128, for a strip of zero
# thickness; the thickness correction of the same paper adds an error we take as 1 % in all for t/h <= 0.5.
#
# Stripline: H. A. Wheeler, "Transmission-line properties of a strip line between parallel planes", IEEE Trans.
# MTT-26, 1978, pp. 866-876, in the form of B. C. Wadell, "Transmission Line Design Handbook", Artech House 1991,
# section 3.5.1: stated better than 0.5 % for w/(b - t) < 10; we take 1 % for 0.05 <= w/(b - t) <= 10 and
# t/b <= 0.25. For t = 0 it agrees with S. B. Cohn's exact conformal map ("Characteristic impedance of the
# shielded-strip transmission line", IRE Trans. MTT-2, 1954), which the tests check.
#
# Offset stripline (h1 != h2): the line seen as two half-lines, each half of a symmetric stripline of spacing
# 2 h + t, their capacitances added: Z0 = 2 Z1 Z2 / (Z1 + Z2) (Wadell section 3.5.3; IPC-2141A, 2004, offset
# stripline). Accuracy about 3 % while the nearer plane is at least a tenth as far as the farther one.


def microstrip(w: float, h: float, t: float, er: float, mask: Optional[tuple] = None) -> Line:
    """A surface microstrip: a strip w wide and t thick on a dielectric h thick of permittivity er over a plane.
    mask: (thickness, er) of solder mask over it; its effect is bounded, not computed (Part 6)."""
    model = 'microstrip (Hammerstad-Jensen 1980)'
    if not (h > 0 and w > 0 and t >= 0):
        return outside(model, 'width and height must be positive')
    u, tn = w / h, t / h
    if not 0.01 <= u <= 100:
        return outside(model, f'w/h = {u:.3g} lies outside 0.01..100')
    if not 1 <= er <= 128:
        return outside(model, f'er = {er:g} lies outside 1..128')
    if tn > 0.5:
        return outside(model, f't/h = {tn:.3g} exceeds 0.5')
    z0, eff = _hammerstad_jensen(u, tn, er)
    accuracy = 0.01 if t else 0.003
    if mask is None:
        return _line(model, z0, eff, accuracy)
    low, high, eff_high = mask_bound(z0, eff, er, mask[1])
    note = (
        f'solder mask {mask[0]:g} mm (er {mask[1]:g}) bounded: {low:.1f} ohm if it filled the space above, '
        f'{high:.1f} ohm without it'
    )
    return _line(model + ' under solder mask', math.sqrt(low * high), math.sqrt(eff * eff_high), accuracy, [note],
                 (low, high))  # fmt: skip


def _hammerstad_jensen(u, tn, er):
    """(Z0, er_eff) of a microstrip of normalised width u = w/h and thickness tn = t/h."""
    if tn > 0:
        du1 = tn / math.pi * math.log(1 + 4 * math.e / (tn / math.tanh(math.sqrt(6.517 * u)) ** 2))
        dur = 0.5 * (1 + 1 / math.cosh(math.sqrt(max(er - 1, 0.0)))) * du1
    else:
        du1 = dur = 0.0
    u1, ur = u + du1, u + dur
    z_r, z_1 = _z01(ur), _z01(u1)
    eff_r = _eps_hj(ur, er)
    return z_r / math.sqrt(eff_r), eff_r * (z_1 / z_r) ** 2


def _z01(u):
    """Impedance of an air microstrip of normalised width u (Hammerstad-Jensen)."""
    f = 6 + (2 * math.pi - 6) * math.exp(-((30.666 / u) ** 0.7528))
    return ETA0 / (2 * math.pi) * math.log(f / u + math.sqrt(1 + (2 / u) ** 2))


def _eps_hj(u, er):
    """Effective permittivity of a microstrip of zero thickness (Hammerstad-Jensen)."""
    a = 1 + math.log((u**4 + (u / 52) ** 2) / (u**4 + 0.432)) / 49 + math.log(1 + (u / 18.1) ** 3) / 18.7
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    return (er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b)


def stripline(w: float, h1: float, h2: float, t: float, er: float) -> Line:
    """A stripline: a strip w wide and t thick, h1 of dielectric below it and h2 above it to the two planes, all of
    permittivity er. Symmetric when h1 and h2 differ by at most 2 % of the spacing, else offset."""
    model = 'stripline (Wheeler 1978)'
    if not (w > 0 and h1 > 0 and h2 > 0 and t >= 0):
        return outside(model, 'width and heights must be positive')
    b = h1 + h2 + t
    if abs(h1 - h2) <= 0.02 * b:
        return _symmetric_stripline(w, b, t, er, model)
    model = 'offset stripline (Wheeler 1978, parallel half-lines)'
    if min(h1, h2) < 0.1 * max(h1, h2):
        return outside(model, f'the nearer plane is less than a tenth as far as the other ({h1:g} / {h2:g} mm)')
    one, two = (_symmetric_stripline(w, 2 * h + t, t, er, model) for h in (h1, h2))
    for half in (one, two):
        if not half.valid:
            return half
    z0 = 2 * one.z0 * two.z0 / (one.z0 + two.z0)
    return _line(model, z0, er, 0.03)


def _symmetric_stripline(w, b, t, er, model):
    x = t / b
    if x > 0.25:
        return outside(model, f't/b = {x:.3g} exceeds 0.25')
    ratio = w / (b - t)
    if not 0.05 <= ratio <= 10:
        return outside(model, f'w/(b - t) = {ratio:.3g} lies outside 0.05..10')
    if not 1 <= er <= 128:
        return outside(model, f'er = {er:g} lies outside 1..128')
    z0 = _wheeler(w, b, t) / math.sqrt(er)
    return _line(model, z0, er, 0.01)


def _wheeler(w, b, t):
    """Impedance in air of a symmetric stripline (Wheeler 1978, Wadell 3.5.1.1)."""
    x = t / b
    if x > 0:
        n = 2 / (1 + 2 / 3 * x / (1 - x))
        dw = x / (math.pi * (1 - x)) * (1 - 0.5 * math.log((x / (2 - x)) ** 2 + (0.0796 * x / (w / b + 1.1 * x)) ** n))
    else:
        dw = 0.0
    m = w / (b - t) + dw
    a = 8 / (math.pi * m)
    return 30 * math.log(1 + 4 / (math.pi * m) * (a + math.sqrt(a * a + 6.27)))


# ---- Part 3: edge-coupled pairs ----
#
# Coupled microstrip: R. Garg and I. J. Bahl, "Characteristics of coupled microstriplines", IEEE Trans. MTT-27,
# 1979, pp. 700-705 (also K. C. Gupta et al., "Microstrip Lines and Slotlines", 2nd ed., section 8.3): even and
# odd mode capacitances from the single line, stated within 3 % for 0.2 <= w/h <= 2, 0.05 <= s/h <= 2, er >= 1;
# against Kirschning and Jansen's more accurate fit at a tight gap (s/h = 1/6) the odd mode is 3.8 % high, so we
# take 4 %. The single line inside comes from Hammerstad-Jensen; the strip thickness enters as Hammerstad-Jensen's
# effective width, an estimate beyond the zero-thickness paper, so with t > 0 we take 6 % (t/h <= 0.25).
#
# Coupled stripline: S. B. Cohn, "Shielded coupled-strip transmission line", IRE Trans. MTT-3, 1955, pp. 29-38:
# exact for zero thickness. The thickness is applied as the ratio Wheeler's single line gives between thickness t
# and zero, an estimate we take as 2 % for t/b <= 0.1 (and 0.05 <= w/b, 0.02 <= s/b). Offset: parallel half-lines
# as for the single stripline, 5 %.


def coupled_microstrip(w: float, s: float, h: float, t: float, er: float, mask: Optional[tuple] = None) -> Line:
    """Two strips w wide, s apart (edge to edge), on a dielectric h of permittivity er over a plane; z0 is the
    differential impedance 2 Z_odd."""
    model = 'edge-coupled microstrip (Garg-Bahl 1979)'
    if not (w > 0 and s > 0 and h > 0 and t >= 0):
        return outside(model, 'width, gap and height must be positive')
    tn = t / h
    if tn > 0.25:
        return outside(model, f't/h = {tn:.3g} exceeds 0.25')
    we = w
    if tn > 0:
        u = w / h
        du1 = tn / math.pi * math.log(1 + 4 * math.e / (tn / math.tanh(math.sqrt(6.517 * u)) ** 2))
        we = w + h * 0.5 * (1 + 1 / math.cosh(math.sqrt(max(er - 1, 0.0)))) * du1
    if not 0.2 <= we / h <= 2:
        return outside(model, f'w/h = {we / h:.3g} (with the thickness) lies outside 0.2..2')
    if not 0.05 <= s / h <= 2:
        return outside(model, f's/h = {s / h:.3g} lies outside 0.05..2')
    if not er >= 1:
        return outside(model, 'er must be at least 1')
    z_odd, z_even, e_odd, e_even = _garg_bahl(we / h, s / h, er)
    accuracy = 0.06 if t else 0.04
    modes = (z_odd, z_even, e_odd, e_even)
    if mask is None:
        return _line(model, 2 * z_odd, e_odd, accuracy, modes=modes)
    low, high, e_high = mask_bound(2 * z_odd, e_odd, er, mask[1])
    note = (
        f'solder mask {mask[0]:g} mm (er {mask[1]:g}) bounded: {low:.1f} ohm differential if it filled the space '
        f'above and between, {high:.1f} ohm without it'
    )
    return _line(model + ' under solder mask', math.sqrt(low * high), math.sqrt(e_odd * e_high), accuracy, [note],
                 (low, high), modes)  # fmt: skip


def _garg_bahl(u, g, er):
    """(Z_odd, Z_even, er_odd, er_even) of coupled microstrips of normalised width u and gap g."""

    def capacitances(er_):
        z0, eff = _hammerstad_jensen(u, 0.0, er_)
        cp = EPS0 * er_ * u
        cf = (math.sqrt(eff) / (C0 * z0) - cp) / 2
        a = math.exp(-0.1 * math.exp(2.33 - 2.53 * u))
        cf2 = cf / (1 + a / g * math.tanh(8 * g)) * math.sqrt(er_ / eff)
        k = g / (g + 2 * u)
        cga = EPS0 * _k_ratio(k)
        cgd = EPS0 * er_ / math.pi * math.log(1 / math.tanh(math.pi * g / 4)) + 0.65 * cf * (
            0.02 * math.sqrt(er_) / g + 1 - er_**-2
        )
        return cp + cf + cf2, cp + cf + cga + cgd

    even, odd = capacitances(er)
    even_air, odd_air = capacitances(1.0)
    z_even = 1 / (C0 * math.sqrt(even * even_air))
    z_odd = 1 / (C0 * math.sqrt(odd * odd_air))
    return z_odd, z_even, odd / odd_air, even / even_air


def coupled_stripline(w: float, s: float, h1: float, h2: float, t: float, er: float) -> Line:
    """Two strips w wide, s apart, between two planes (h1 below, h2 above); z0 is the differential impedance."""
    model = 'edge-coupled stripline (Cohn 1955)'
    if not (w > 0 and s > 0 and h1 > 0 and h2 > 0 and t >= 0):
        return outside(model, 'width, gap and heights must be positive')
    if not 1 <= er <= 128:
        return outside(model, f'er = {er:g} lies outside 1..128')
    b = h1 + h2 + t
    if abs(h1 - h2) <= 0.02 * b:
        found = _cohn_pair(w, s, b, t, er, model)
        return found if not found.valid else _line(model, 2 * found.modes[0], er, found.accuracy, modes=found.modes)
    model = 'offset edge-coupled stripline (Cohn 1955, parallel half-lines)'
    if min(h1, h2) < 0.1 * max(h1, h2):
        return outside(model, f'the nearer plane is less than a tenth as far as the other ({h1:g} / {h2:g} mm)')
    halves = [_cohn_pair(w, s, 2 * h + t, t, er, model) for h in (h1, h2)]
    for half in halves:
        if not half.valid:
            return half
    (o1, e1, _, _), (o2, e2, _, _) = (half.modes for half in halves)
    z_odd, z_even = 2 * o1 * o2 / (o1 + o2), 2 * e1 * e2 / (e1 + e2)
    return _line(model, 2 * z_odd, er, 0.05, modes=(z_odd, z_even, er, er))


def _cohn_pair(w, s, b, t, er, model):
    """A Line whose modes are (Z_odd, Z_even, er, er) of a symmetric coupled stripline of spacing b."""
    x = t / b
    if x > 0.1:
        return outside(model, f't/b = {x:.3g} exceeds 0.1')
    if w / b < 0.05 or s / b < 0.02:
        return outside(model, f'w/b = {w / b:.3g} or s/b = {s / b:.3g} below 0.05 / 0.02')
    if w / (b - t) > 10:
        return outside(model, f'w/(b - t) = {w / (b - t):.3g} exceeds 10')
    a, c = math.tanh(math.pi * w / (2 * b)), math.pi * (w + s) / (2 * b)
    k_even, k_odd = a * math.tanh(c), a / math.tanh(c)
    scale = 30 * math.pi / math.sqrt(er)
    thick = _wheeler(w, b, t) / _wheeler(w, b, 0.0) if t else 1.0
    z_even, z_odd = (scale * _k_ratio(k) * thick for k in (k_even, k_odd))
    return _line(model, 2 * z_odd, er, 0.02 if t else 0.005, modes=(z_odd, z_even, er, er))


# ---- Part 4: a board's cross-section ----
#
# stack_of turns Stackup.to_dict() into what the formulas need; cross_section finds, for a track on a layer and the
# reference planes above and below it (layer indices, or None), which kind of line it forms and its heights. Heights
# are the dielectric between the facing copper surfaces, as Stackup.dielectric_mm states them; between a track and a
# plane further than the next layer, the copper layers in between count as dielectric of the same height (they are
# not there under a track that a plane on them would cut, and a board's stackup tables count them that way too).


def stack_of(stackup: Mapping[str, Any]) -> Report:
    """{layers, copper_mm, dielectric_mm, dielectric_er, mask} from Stackup.to_dict(); dielectric_er is None when
    the stackup states no permittivity, and the impedance is then not computed."""
    layers = list(stackup['copper_layers'])
    copper = [float(stackup.get('copper_thickness_mm', {}).get(l, 0.035)) for l in layers]
    mask = (stackup['mask_mm'], stackup.get('mask_er') or 3.5) if stackup.get('mask_mm') else None
    return dict(
        layers=layers,
        copper_mm=copper,
        dielectric_mm=list(stackup.get('dielectric_mm') or []),
        dielectric_er=list(stackup.get('dielectric_er') or []) or None,
        mask=mask,
        mask_er_stated=stackup.get('mask_er') is not None,
    )


def missing(stack: Mapping[str, Any]) -> str:
    """What the stackup lacks for an impedance, in words that name the exact Stackup argument to set and give a
    typical value as an example the author confirms with the board house (never applied by itself); '' when
    nothing is missing. Compile-time impedance, `pcbdc sim --layout` and the budget translation all say this."""
    gaps = len(stack['layers']) - 1
    if len(stack['dielectric_mm']) != gaps:
        example = ', '.join(['0.2104', '1.065', '0.2104'] if gaps == 3 else ['1.51'] if gaps == 1 else ['...'] * gaps)
        return (
            f'the stackup states no dielectric thicknesses: set Stackup(dielectric_mm=(...)), {gaps} from the top '
            f'(for example dielectric_mm=({example}{"," if gaps == 1 else ""}) for a common 1.6 mm board: '
            "an example only, take the board house's stackup table)"
        )
    if not stack['dielectric_er']:
        example = ', '.join(['4.4'] * gaps)
        return (
            f'the stackup states no permittivity: set Stackup(dielectric_er=(...)), one per dielectric in the order of '
            f'dielectric_mm (FR-4 is typically 4.2 to 4.6 at 1 GHz, for example dielectric_er=({example}'
            f"{',' if gaps == 1 else ''}): an example only, confirm it with the board house's laminate data; "
            'pcbdc never applies a default)'
        )
    if stack['mask'] and not stack['mask_er_stated']:
        return (
            'the stackup states a solder mask thickness but no permittivity: set Stackup(mask_er=...) (a liquid '
            'solder mask is typically 3.3 to 4, for example mask_er=3.8: an example only, confirm it with the board '
            'house)'
        )
    return ''


def cross_section(stack: Mapping[str, Any], layer: int, above: Optional[int], below: Optional[int]) -> Report:
    """The line a track on `layer` forms with reference planes on layers `above` and `below` (None: none on that
    side): {kind: microstrip | stripline, h | h1, h2, t, er, mask} or {kind: None, reason}."""
    last = len(stack['layers']) - 1
    t = stack['copper_mm'][layer]
    planes = [p for p in (above, below) if p is not None]
    if not planes:
        return dict(kind=None, reason='no reference plane on either side')
    if layer in (0, last) and len(planes) == 1:
        h, er = _between(stack, layer, planes[0])
        return dict(kind='microstrip', h=h, t=t, er=er, mask=stack['mask'])
    if len(planes) == 2:
        h2, er2 = _between(stack, layer, above)
        h1, er1 = _between(stack, layer, below)
        er = (er1 * h1 + er2 * h2) / (h1 + h2)
        return dict(kind='stripline', h1=h1, h2=h2, t=t, er=er, mixed=abs(er1 - er2) > 0.05)
    return dict(
        kind=None,
        reason=f'an inner layer with a plane on one side only ({stack["layers"][planes[0]]}): an embedded '
        'microstrip, which pcbdc does not model; add a plane on the other side or route on an outer layer',
    )


def _between(stack, a, b):
    """(height mm, thickness-weighted permittivity) of the material between the facing surfaces of layers a, b."""
    lo, hi = sorted((a, b))
    gaps = stack['dielectric_mm'][lo:hi]
    metal = stack['copper_mm'][lo + 1 : hi]
    ers = stack['dielectric_er'][lo:hi]
    height = sum(gaps) + sum(metal)
    er = (sum(g * e for g, e in zip(gaps, ers)) + sum(metal) * (sum(ers) / len(ers))) / height
    return height, er


def line_on(
    stack: Mapping[str, Any],
    layer: int,
    above: Optional[int],
    below: Optional[int],
    width: float,
    gap: Optional[float] = None,
) -> Line:
    """The Line a track of `width` (a pair: two tracks `gap` apart) forms on `layer` between the given planes."""
    lacking = missing(stack)
    if lacking:
        return outside('cross-section', lacking)
    x = cross_section(stack, layer, above, below)
    if x['kind'] is None:
        return outside('cross-section', x['reason'])
    notes = (
        ['dielectrics of different permittivity on the two sides: their thickness-weighted mean']
        if x.get('mixed')
        else []
    )
    if x['kind'] == 'microstrip':
        found = (
            microstrip(width, x['h'], x['t'], x['er'], x['mask'])
            if gap is None
            else coupled_microstrip(width, gap, x['h'], x['t'], x['er'], x['mask'])
        )
    elif gap is None:
        found = stripline(width, x['h1'], x['h2'], x['t'], x['er'])
    else:
        found = coupled_stripline(width, gap, x['h1'], x['h2'], x['t'], x['er'])
    return found._replace(notes=found.notes + tuple(notes)) if notes else found


# ---- Part 5: the inverse ----


def width_for(
    target: float,
    stack: Mapping[str, Any],
    layer: int,
    above: Optional[int],
    below: Optional[int],
    *,
    gap: Optional[float] = None,
    low: float = 0.05,
    high: float = 10.0,
) -> Optional[float]:
    """The track width in mm (for a pair: at the given gap) whose impedance on the layer is `target` ohms, found
    by bisection between low and high; None when no width in that range gives it inside the model's validity.
    The impedance falls as the width grows, so a target above Z(low) needs a narrower track than low allows."""

    def z(w):
        found = line_on(stack, layer, above, below, w, gap)
        return found.z0 if found.valid else None

    return bisect(z, target, low, high)


def bisect(z: Callable[[float], Optional[float]], target: float, low: float, high: float) -> Optional[float]:
    """The x in low..high (low > 0) where the falling function z(x) meets target (to 1e-5 relative); z returns None
    outside its validity, and the search keeps to the part of low..high where it is valid."""
    xs = [low * (high / low) ** (i / 200) for i in range(201)]  # log-spaced: validity ranges are ratios
    values = [z(x) for x in xs]
    for (a, za), (b, zb) in zip(zip(xs, values), zip(xs[1:], values[1:])):
        if za is None or zb is None or not zb <= target <= za:
            continue
        for _ in range(80):
            m = (a + b) / 2
            zm = z(m)
            if zm is None:
                return None
            a, b = (m, b) if zm > target else (a, m)
            if b - a <= 1e-5 * b:
                break
        return round((a + b) / 2, 5)
    return None


# ---- Part 6: helpers ----


def _k_ratio(k: float) -> float:
    """K(k') / K(k), the ratio of complete elliptic integrals of the first kind with k' = sqrt(1 - k^2)."""
    return elliptic_k(math.sqrt(1 - k * k)) / elliptic_k(k)


def elliptic_k(k: float) -> float:
    """The complete elliptic integral of the first kind K(k), by the arithmetic-geometric mean."""
    a, b = 1.0, math.sqrt(1 - k * k)
    if b == 0:
        return math.inf
    for _ in range(60):
        a, b = (a + b) / 2, math.sqrt(a * b)
        if abs(a - b) <= 1e-15 * a:
            break
    return math.pi / (2 * a)


def mask_bound(z0: float, er_eff: float, er: float, mask_er: float) -> tuple:
    """(low, high, er_eff high) of a line under solder mask. High: the bare line. Low: the line with the mask
    filling the whole space above, from the bare line's filling factor q = (er_eff - 1) / (er - 1) (H. A. Wheeler,
    "Transmission-line properties of parallel strips separated by a dielectric sheet", IEEE Trans. MTT-13, 1965;
    the same q as in Hammerstad-Jensen): er_eff = q er + (1 - q) mask_er. A real mask of finite thickness lies
    between the two; the bound is loose for thin mask, and a narrower answer needs a field solver."""
    q = (er_eff - 1) / (er - 1) if er > 1 else 1.0
    covered = q * er + (1 - q) * max(mask_er, 1.0)
    return z0 * math.sqrt(er_eff / covered), z0, covered
