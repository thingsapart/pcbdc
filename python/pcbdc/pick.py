# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Parts by function: "a 3.3 V LDO for 800 mA, Basic, SMD, with a footprint I already have".

    pcbdc parts pick ldo vout=3.3V "iout>=800mA" --class basic --assembly smd --footprint known
    pcbdc parts pick resistor r=5.1k package=0603 --class basic --limit 3
    pcbdc parts pick led,rgb-led color~red --max-price 0.02
    pcbdc parts pick usb-c --assembly smd --sort stock
    pcbdc parts pick "Hall Switches" "vin<=3.3V"               # any JLC subcategory text works too
    pcbdc parts functions                                     # the vocabulary: names, subcategories, field aliases

A function is a named group of JLC catalogue subcategories with short aliases for the fields that decide it (vout,
iout, r, c, pitch, ...). Conditions are FIELD OP VALUE:

    =  equal number (within 0.5 %), or inside a range ("Voltage - Supply: 2.5V~6V" matches vin=5V); text: substring
    >= <= > <   numbers; on a range, >= reads its top (what the part can take) and <= its bottom
    ~  text substring, case ignored (color~red, type~Type-C)

A value may list several figures ("RDS(on): 47mΩ@10V, 60mΩ@4.5V", "Voltage - Supply: 3.3V, 5V"). VALUE@CONDITION
reads the figure at that test condition, within 0.5 % (rds<=100mΩ@4.5V; none listed there: the part is left out).
@<= and @>= read every figure measured within that bound, for the direction in which a figure is a safe stand-in:
rds<=100mΩ@<=4.5V (RDS(on) falls as the gate drive rises), dropout<=1.3V@>=300mA (dropout grows with current):
one of them that holds is enough, and only a figure at the bound itself shows a failure. The direction is physics
of the field, so the condition states it. Otherwise =
matches any figure, and a bound has to hold for every figure: a part whose figures disagree is left out, because
the first one may be the flattering one.

Ratings are mostly maxima written as one number (an LDO's "Voltage - Supply: 15V", a switch's "Current Rating"), so
ask for them with >= (vin>=5V, i>=1A); = suits values (r=5.1k, vout=3.3V, pitch=2.54mm).

FIELD is an alias of the function, a global alias (vin, v, i, pins, ...), an attribute name of the catalogue (case
ignored) or a unique part of one; `package` and `mfr` filter those columns. Values carry SI prefixes and units as the
catalogue writes them: 4.7uF, 800mA, 5.1k, 100mΩ, ±1%.

Each result carries how it is assembled (SMD, THT: JLCPCB solders through-hole parts separately, at a cost per joint)
and the footprint pcbdc already knows for it, best first:

    project    a footprint of the project's assets whose name contains the MPN
    library    a reviewed model of pcbdc.library (which names its footprint)
    kicad      a KiCad standard library footprint: by MPN, or by the package (0603 resistor -> R_0603_1608Metric,
               SOT-23-5, SOIC-8, 2.54 mm pin header, ...). The name is checked against the footprint folders
               found (project assets, [assets] global, $PCBDC_ASSET_PATH, $KICAD*_FOOTPRINT_DIR); 'kicad?' means
               KiCad's own library is not among them here, so the name is unchecked.
    -          none: draw it from the datasheet, or as a last resort `pcbdc parts easyeda` (personal use only)

A known footprint is only a starting point: the house's pad numbering and polarity still need checking
(`pcbdc parts orient`), and every rating a design relies on comes from the datasheet, not from the catalogue's
attributes, which are scraped and occasionally wrong.

Parts
  1. The vocabulary: FUNCTIONS, ALIASES
  2. Quantities and conditions: quantity, parse_condition, verdict (figures), matches
  3. Assembly method and package names
  4. Known footprints: footprint_folders, known_footprint
  5. The search: pick
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

# ---- Part 1: the vocabulary ----


@dataclass(frozen=True)
class Function:
    """A kind of part: the catalogue subcategories it lives in, conditions every part must meet, field aliases (also
    the columns shown) and the footprint family used to name a KiCad standard footprint from the package."""

    subcategories: tuple[str, ...]
    aliases: Mapping[str, str | tuple[str, ...]] = field(default_factory=dict)  # several fields: tried in order
    require: tuple[str, ...] = ()
    family: str = ''
    note: str = ''


F = Function
CHIP_FAMILIES = {
    'R': 'Resistor_SMD:R',
    'C': 'Capacitor_SMD:C',
    'L': 'Inductor_SMD:L',
    'LED': 'LED_SMD:LED',
    'D': 'Diode_SMD:D',
    'FUSE': 'Fuse:Fuse',
}

LDO = ('Voltage Regulators - Linear, Low Drop Out (LDO) Regulators', 'Linear Voltage Regulators (LDO)')
DCDC = ('DC-DC Converters', 'DC-DC Controllers')
FUNCTIONS: dict[str, Function] = {
    # passives
    'resistor': F(
        ('Chip Resistor - Surface Mount', 'Through Hole Resistors'),
        dict(r='Resistance', tol='Tolerance', power='Power(Watts)'),
        family='R',
    ),
    'capacitor': F(
        ('Multilayer Ceramic Capacitors MLCC - SMD/SMT', 'Multilayer Ceramic Capacitors MLCC - Leaded'),
        dict(c='Capacitance', v='Voltage Rating', dielectric='Temperature Coefficient', tol='Tolerance'),
        family='C',
        note='MLCC; electrolytic, tantalum are their own functions',
    ),
    'electrolytic': F(
        (
            'Aluminum Electrolytic Capacitors - SMD',
            'Aluminum Electrolytic Capacitors - Leaded',
            'Polymer Aluminum Capacitors',
            'Hybrid Aluminum Electrolytic Capacitors',
        ),
        dict(c='Capacitance', v='Voltage Rating', ripple='Ripple Current', d='Diameter'),
    ),
    'tantalum': F(
        ('Tantalum Capacitors',), dict(c='Capacitance', v='Voltage Rating', esr='Equivalent Series Resistance(ESR)')
    ),
    'inductor': F(
        ('Power Inductors', 'Inductors (SMD)'),
        dict(l='Inductance', i='Current Rating', isat='Current - Saturation(Isat)', dcr='DC Resistance(DCR)'),
        family='L',
    ),
    'ferrite': F(
        ('Ferrite Beads',), dict(z='Impedance @ Frequency', i='Current Rating', dcr='DC Resistance(DCR)'), family='L'
    ),
    'crystal': F(
        ('Crystals',),
        dict(
            f='Frequency',
            cl='Load Capacitance',
            ppm='Normal temperature Frequency Tolerance',
            esr='Equivalent Series Resistance(ESR)',
        ),
    ),
    'oscillator': F(('Crystal Oscillators',), dict(f='Frequency', vin='Voltage - Supply', out='Output Type')),
    'ntc': F(
        ('NTC Thermistors',),
        dict(r='Resistance @ 25℃', b='B Constant (25℃/50℃)', tol='Resistance Tolerance'),
        family='R',
    ),
    'potentiometer': F(('Potentiometers, Variable Resistors',), dict(r='Resistance', power='Power(Watts)')),
    # diodes and protection
    'led': F(
        ('LED Indication - Discrete',),
        dict(color='Illumination Color', vf='Voltage - Forward(Vf)', mcd='Luminous Intensity'),
        family='LED',
    ),
    'rgb-led': F(('RGB LEDs(Built-In IC)', 'RGB LEDs'), dict(vin='Voltage - Supply')),
    'diode': F(
        ('Diodes - General Purpose', 'Switching Diodes', 'Fast Recovery / High Efficiency Diodes'),
        dict(v='Voltage - DC Reverse(Vr)', i='Current - Rectified', vf='Voltage - Forward(Vf@If)'),
        family='D',
    ),
    'schottky': F(
        ('Schottky Diodes', 'Schottky Barrier Diodes (SBD)'),
        dict(v='Voltage - DC Reverse(Vr)', i='Current - Rectified', vf='Voltage - Forward(Vf@If)'),
        family='D',
    ),
    'zener': F(('Zener Diodes',), dict(vz='Zener Voltage(Nom)', power='Pd - Power Dissipation'), family='D'),
    'tvs': F(
        ('ESD And Surge Protection (TVS/ESD)', 'TVS', 'ESD Protection Devices'),
        dict(
            vrwm='Reverse Stand-Off Voltage (Vrwm)',
            vclamp='Clamping Voltage',
            ch='Number of Channels',
            polarity='Polarity',
            cj='Junction Capacitance',
        ),
        family='D',
        note='TVS and ESD arrays',
    ),
    'polyfuse': F(
        ('Resettable Fuses',), dict(hold='Hold Current', trip='Trip Current', v='Voltage - Max'), family='FUSE'
    ),
    'fuse': F(('Disposable Fuses', 'Fuses'), dict(i='Current Rating', v='Voltage Rating (DC)'), family='FUSE'),
    # transistors
    'mosfet': F(
        ('MOSFETs',),
        dict(
            type=('Type', 'Number'),  # 'P-Channel', or '1 P-Channel' in records without Type (AO3401A)
            v='Drain to Source Voltage',
            id='Current - Continuous Drain(Id)',
            rds='RDS(on)',
            vth='Gate Threshold Voltage (Vgs(th))',
        ),
    ),
    'bjt': F(
        ('Bipolar (BJT)', 'Digital Transistors'),
        dict(type='type', v='Collector - Emitter Voltage VCEO', ic='Current - Collector(Ic)', hfe='DC Current Gain'),
    ),
    # power
    'ldo': F(
        LDO,
        dict(
            vout='Output Voltage',
            iout='Output Current',
            vin='Voltage - Supply',
            dropout='Voltage Dropout',
            iq='standby current',
        ),
        note='linear regulators (fixed and adjustable)',
    ),
    'buck': F(
        DCDC,
        dict(
            vout='Output Voltage',
            iout='Output Current',
            vin='Voltage - Supply',
            fsw='Frequency - Switching',
            topology='Topology',
        ),
        require=('topology~buck',),
        note='step-down converters',
    ),
    'boost': F(
        DCDC,
        dict(
            vout='Output Voltage',
            iout='Output Current',
            vin='Voltage - Supply',
            fsw='Frequency - Switching',
            topology='Topology',
        ),
        require=('topology~boost',),
        note='step-up converters',
    ),
    'dc-dc': F(DCDC, dict(vout='Output Voltage', iout='Output Current', vin='Voltage - Supply', topology='Topology')),
    'load-switch': F(
        ('Power Distribution Switches',),
        dict(vin='Voltage - Supply', iout='Maximum Continuous Current', rds='RDS(on)', ch='Number of Channels'),
    ),
    'charger': F(
        ('Battery Management', 'Battery Management ICs'),
        dict(
            vin='Voltage - Supply',
            iout='Charge Current - Max',
            vbat='Charging Saturation Voltage',
            cells='Number of Cells',
            chem='Type of Battery',
        ),
    ),
    'reference': F(('Voltage Reference',), dict(vout='Output Voltage', tol='Tolerance', tc='Temperature Coefficient')),
    'supervisor': F(
        ('Supervisor And Reset ICs', 'Monitors & Reset Circuits'),
        dict(vth='Threshold Voltage', out='Output Type', vin='Voltage - Supply'),
    ),
    'led-driver': F(('LED Drivers',), dict(vin='Voltage - Input(DC)', iout='Output Current', topology='Topology')),
    # analog and logic
    'opamp': F(
        ('Operational Amplifier', 'Precision Op Amps'),
        dict(ch='Number of Channels', gbw='Gain Bandwidth Product', vos='Vos - Input Offset Voltage', sr='Slew Rate'),
    ),
    'comparator': F(
        ('Comparators',), dict(ch='Number of Channels', vin='Single Supply', delay='Propagation Delay Time')
    ),
    'audio-amp': F(('Audio Amplifiers',), dict(vin='Voltage - Supply', pout='Output Power', cls='Class')),
    'adc': F(
        ('Analog To Digital Converters (ADC)', 'Analog To Digital Converters (ADCs)'), dict(vin='Voltage - Supply')
    ),
    'dac': F(
        ('Digital To Analog Converters (DAC)', 'Digital To Analog Converters (DACs)'), dict(vin='Voltage - Supply')
    ),
    'mux': F(('Analog Switches, Multiplexers',), dict(vin='Voltage - Supply', ron='Ron', circuit='Switch Circuit')),
    'logic': F(
        ('Logic Gates', 'Inverters', 'Buffers, Drivers, Receivers, Transceivers', 'Flip Flops', 'Latches'),
        dict(type='Logic Type', vin='Voltage - Supply', series='Series'),
    ),
    'shift-register': F(('Shift Registers',), dict(fn='Function', vin='Voltage - Supply', series='Series')),
    'level-shifter': F(
        ('Translators, Level Shifters',),
        dict(ch='Number of Circuits', va='Voltage - Supply(VCCA)', vb='Voltage - Supply(VCCB)'),
    ),
    'io-expander': F(('I/O Expanders',), dict(io='Number of I/O', bus='Interface', vin='Voltage - Supply')),
    # digital
    'mcu': F(
        ('Microcontrollers (MCU/MPU/SOC)', 'Microcontroller Units (MCUs/MPUs/SOCs)'),
        dict(
            core='CPU Core',
            mhz='CPU Maximum Speed',
            flash='Program Storage Size',
            ram='RAM Size',
            io='Number of I/O',
            vin='Voltage - Supply',
        ),
    ),
    'usb-uart': F(('USB Converters',), dict(vin='Voltage - Supply', usb='USB Protocol')),
    'eeprom': F(('EEPROM',), dict(size='Memory Size', bus='Interface', vin='Voltage - Supply')),
    'flash': F(('NOR FLASH',), dict(size='Memory Size', bus='Interface', vin='Voltage - Supply')),
    'rtc': F(('Real Time Clocks',), dict(bus='Interface', vin='Voltage - Supply')),
    # sensors and audio
    'temperature-sensor': F(('Temperature Sensors',), dict(bus='Interface', tol='Tolerance', vin='Voltage - Supply')),
    'accelerometer': F(
        ('Accelerometers',), dict(bus='Interface', range='Acceleration Measurement Range (MAX)', vin='Voltage - Supply')
    ),
    'microphone': F(
        ('MEMS Microphones', 'Microphones'), dict(sens='Sensitivity', snr='S/N Ratio', vin='Voltage - Supply')
    ),
    'buzzer': F(('Buzzers',), dict(vin='Voltage - Supply', driver='Driver Circuitry', f='Frequency')),
    # switches and relays
    'tact-switch': F(
        ('Tactile Switches',),
        dict(l='Length', w='Width', h='Switch Height', force='Operating Force', mount='Mounting Type'),
    ),
    'slide-switch': F(
        ('Slide Switches',), dict(circuit='Circuit', i='Current Rating', v='Voltage Rating', mount='Mounting Type')
    ),
    'pushbutton': F(
        ('Pushbutton Switches',), dict(circuit='Circuit', latch='Self Lock / No Lock', i='Contact Current')
    ),
    'dip-switch': F(('DIP Switches',), dict(n='Number of Positions', pitch='Lead Pitch')),
    'encoder': F(('Rotary Encoders',), dict(detents='Number of Detents / Pulses (Incremental)')),
    'relay': F(('Signal Relays', 'Power Relays'), dict(coil='Coil Voltage', form='Contact Form')),
    # connectors
    'usb-c': F(
        ('USB Connectors',),
        dict(type='Connector Type', pins='Number of Contacts', mount='Mounting Type', i='Current Rating-Power'),
        require=('type~type-c',),
    ),
    'usb': F(('USB Connectors',), dict(type='Connector Type', pins='Number of Contacts', mount='Mounting Type')),
    'pin-header': F(
        ('Pin Headers',),
        dict(pitch='Pitch', pins='Number of Pins', rows='Number of Rows', layout='Pin Structure'),
        family='HEADER',
    ),
    'socket': F(
        ('Female Headers',),
        dict(pitch='Pitch', pins='Number of Positions', rows='Number of Rows', layout='Holes Structure'),
        family='SOCKET',
        note='female headers',
    ),
    'wire-to-board': F(
        ('Wire To Board Connector',),
        dict(pitch='Pitch', pins='Number of Pins', layout='Pins Structure', mount='Mounting Type'),
        note='JST-style connectors',
    ),
    'terminal-block': F(
        ('Screw Terminal Blocks', 'Pluggable System Terminal Block', 'Spring Clamp System Terminal Block'),
        dict(pitch='Pitch', pins='Number of Pins', i='Current Rating'),
    ),
    'ffc': F(
        ('FFC, FPC (Flat Flexible) Connector Assemblies',),
        dict(pitch='Pitch', pins='Number of Contacts', contact='Contact Type', mount='Mounting Type'),
    ),
    'dc-jack': F(
        ('DC Power Connectors',), dict(pin='Inside Contact Diameter', i='Current Rating', mount='Mounting Type')
    ),
    'audio-jack': F(
        ('Audio Connectors (Headphones)',), dict(type='Connector Type', poles='Rank Number', mount='Mounting Style')
    ),
    'sd-card': F(('SD Card / Memory Card Connector',), dict(card='Card Type', mode='Card Connection Mode')),
    'battery-holder': F(('Button And Strip Battery Connector',), {}),
}
SYNONYMS = {
    'cap': 'capacitor',
    'mlcc': 'capacitor',
    'res': 'resistor',
    'regulator': 'ldo',
    'step-down': 'buck',
    'step-up': 'boost',
    'esd': 'tvs',
    'pptc': 'polyfuse',
    'header': 'pin-header',
    'female-header': 'socket',
    'jst': 'wire-to-board',
    'switch': 'slide-switch',
    'button': 'tact-switch',
    'xtal': 'crystal',
    'type-c': 'usb-c',
    'fet': 'mosfet',
    'transistor': 'bjt',
    'op-amp': 'opamp',
    'bead': 'ferrite',
}

# Aliases every function understands, each tried in order against the part's attribute names.
ALIASES: dict[str, tuple[str, ...]] = {
    'vin': ('Voltage - Supply', 'Voltage - Input(DC)', 'Single Supply', 'Voltage - Supply(VCCA)'),
    'v': (
        'Voltage Rating',
        'Voltage - DC Reverse(Vr)',
        'Drain to Source Voltage',
        'Collector - Emitter Voltage VCEO',
        'Voltage - Max',
        'Voltage Rating (DC)',
        'Voltage Rating (Max)',
        'Reverse Stand-Off Voltage (Vrwm)',
    ),
    'i': (
        'Current Rating',
        'Current - Rectified',
        'Output Current',
        'Contact Current',
        'Current Rating-Power',
        'Hold Current',
        'Current - Continuous Drain(Id)',
        'Current - Collector(Ic)',
    ),
    'pins': ('Number of Pins', 'Number of Positions', 'Number of Contacts', 'Number of PINs Per Row'),
    'pitch': ('Pitch', 'Lead Pitch'),
    'color': ('Illumination Color', 'Color', 'Actuator Color'),
    'bus': ('Interface',),
    'ch': ('Number of Channels',),
    'temp': ('Operating Temperature', 'Operating Junction Temperature Range'),
}


def function(name: str) -> tuple[str, Function]:
    """(canonical name, Function) of a vocabulary name or synonym; any other text is a subcategory substring."""
    key = name.strip().lower().replace('_', '-').replace(' ', '-')
    key = SYNONYMS.get(key, key)
    if key in FUNCTIONS:
        return key, FUNCTIONS[key]
    return name, Function((), note='subcategory text')


# ---- Part 2: quantities and conditions ----

PREFIX = {
    'p': 1e-12,
    'n': 1e-9,
    'u': 1e-6,
    'µ': 1e-6,
    'μ': 1e-6,
    'm': 1e-3,
    '': 1.0,
    'k': 1e3,
    'K': 1e3,
    'M': 1e6,
    'G': 1e9,
}
NUMBER = re.compile(r'([-+±]?\d+(?:\.\d+)?)\s*([pnuµμmkKMG]?)(?=([A-Za-zΩ℃°%/]*))')


def _value(number: str, prefix: str, unit: str) -> float:
    x = float(number.replace('±', ''))
    if (prefix + unit).startswith(('mm', 'ppm', 'mil')):  # units whose first letter looks like a prefix
        return x
    return x * PREFIX.get(prefix, 1.0)


def quantity(text: Any) -> tuple[float, float] | None:
    """(low, high) of a catalogue value or a condition value, in base units, or None when it holds no number.

    '800mA' -> (0.8, 0.8); '2.5V~6V' -> (2.5, 6); '±5%' -> (5, 5); '1.1V@800mA' -> (1.1, 1.1) (the part before
    '@'); '5.1k' -> (5100, 5100); '2x40P' -> (2, 2): structures are best matched as text (layout~1x05)."""
    s = str(text).split('@')[0].strip()
    parts = re.split(r'\s*~\s*|\s+to\s+', s, maxsplit=1)
    values = []
    for part in parts:
        m = NUMBER.match(part.strip())  # a value is a number only when it starts with one ('Cortex-M0+' is text)
        if not m:
            return None
        values.append(_value(m[1], m[2], m[3]))
    if len(values) == 1:
        values.append(values[0])
    return min(values), max(values)


@dataclass(frozen=True)
class Condition:
    field: str
    op: str
    value: str

    def __str__(self) -> str:
        return f'{self.field}{self.op}{self.value}'


CONDITION = re.compile(r'^\s*([^<>=~!]+?)\s*(>=|<=|=|~|>|<)\s*(.+?)\s*$')


def parse_condition(text: str) -> Condition:
    """'iout>=800mA' -> Condition('iout', '>=', '800mA'). Raises ValueError with the accepted forms."""
    m = CONDITION.match(text)
    if not m:
        raise ValueError(f'condition {text!r}: expected FIELD OP VALUE with OP one of = >= <= > < ~ (e.g. vout=3.3V)')
    return Condition(m[1].strip(), m[2], m[3])


def attribute_value(attrs: Mapping[str, Any], field_name: str, fn: Function | None = None) -> tuple[str, Any] | None:
    """(attribute name, value) that FIELD names in a part's attributes: a function alias, a global alias, an exact
    attribute name (case ignored), else the one attribute whose name contains it."""
    lower = {k.lower(): k for k in attrs}
    names: list[str] = []
    key = field_name.lower()
    if fn and key in fn.aliases:
        target = fn.aliases[key]
        names += [target] if isinstance(target, str) else target
    names += ALIASES.get(key, ())
    names.append(field_name)
    for n in names:
        if n.lower() in lower:
            k = lower[n.lower()]
            return k, attrs[k]
    partial = [k for k in attrs if key in k.lower()]
    return (partial[0], attrs[partial[0]]) if len(partial) == 1 else None


FIGURES = re.compile(r',\s+')  # '47mΩ@10V, 60mΩ@4.5V': one figure each; '10,000' and '80mΩ@4.5V,4A' are one


def figures(value: Any) -> list[str]:
    """The figures of a catalogue value: '47mΩ@10V, 60mΩ@4.5V' -> ['47mΩ@10V', '60mΩ@4.5V']."""
    return [f for f in FIGURES.split(str(value).strip()) if f]


def _at(text: str) -> tuple[float, str, str] | None:
    """The test condition of a figure or of a condition value, or None: '60mΩ@4.5V' -> (4.5, 'v', '='); a condition
    may bound it instead, '100mΩ@<=4.5V' -> (4.5, 'v', '<=')."""
    _, sep, at = str(text).partition('@')
    at = at.strip(' ()')
    op = next((o for o in ('<=', '>=') if at.startswith(o)), '=')
    m = NUMBER.match(at[len(op) if op != '=' else 0 :].strip()) if sep else None
    return (_value(m[1], m[2], m[3]), m[3].lower(), op) if m else None


def _same_at(figure: str, at: tuple[float, str, str]) -> bool:
    """Whether a figure was measured at the condition's test condition: equal within 0.5 %, or within its bound."""
    mine = _at(figure)
    if mine is None or (at[1] and mine[1] != at[1]):
        return False
    slack = abs(at[0]) * 0.005 + 1e-15
    return {'=': abs(mine[0] - at[0]) <= slack, '<=': mine[0] <= at[0] + slack, '>=': mine[0] >= at[0] - slack}[at[2]]


def _figure_holds(have: tuple[float, float], op: str, w: float) -> bool:
    lo, hi = have
    if op == '=':
        slack = abs(w) * 0.005 + 1e-15
        return lo - slack <= w <= hi + slack
    return {'>=': hi >= w * (1 - 1e-9), '<=': lo <= w * (1 + 1e-9), '>': hi > w, '<': lo < w}[op]


def verdict(value: Any, cond: Condition) -> tuple[str, str]:
    """(pass | fail | unverified, why) of one attribute value against a condition. A value of several figures
    ('47mΩ@10V, 60mΩ@4.5V'): a condition with '@' (rds<=100mΩ@4.5V) reads the figures at that test condition, and
    is unverified when none is listed there; with '@<=' or '@>=' each figure within the bound is a stand-in no
    better than the design's own condition, so one that holds is a pass, and only a figure at the bound itself
    fails it. Otherwise = holds when any figure matches (a list of options); a bound (>=, <=, >, <) holds when
    every figure does, fails when none does, and is unverified when they disagree."""
    text = str(value)
    if cond.op == '~':
        return ('pass' if cond.value.lower() in text.lower() else 'fail'), ''
    want = quantity(cond.value)
    if want is None:
        return ('pass' if cond.op == '=' and cond.value.lower() in text.lower() else 'fail'), ''
    chosen = figures(text)
    at = _at(cond.value)
    if at is not None:
        chosen = [f for f in chosen if _same_at(f, at)]
        if not chosen:
            return 'unverified', f'no figure at {cond.value.partition("@")[2]}'
    results = [_figure_holds(have, cond.op, want[0]) for have in map(quantity, chosen) if have is not None]
    if not results:
        return ('pass' if cond.op == '=' and cond.value.lower() in text.lower() else 'fail'), ''
    if at is not None and at[2] != '=':  # stand-ins no better than the design's own test condition
        if any(results):
            return 'pass', ''
        if any(_same_at(f, (at[0], at[1], '=')) for f in chosen):
            return 'fail', ''
        where = cond.value.partition('@')[2]
        return 'unverified', f'only figures further from {where} are listed, and they do not hold'
    if cond.op == '=' or len(set(results)) == 1:
        return ('pass' if any(results) else 'fail'), ''
    hint = ': give the test condition (FIELD<=VALUE@CONDITION)' if '@' in text and at is None else ''
    return 'unverified', f'its figures disagree{hint}'


def holds(value: Any, cond: Condition) -> bool:
    """Whether one attribute value meets the condition (verdict pass; see the module docstring)."""
    return verdict(value, cond)[0] == 'pass'


def matches(row: Mapping[str, Any], conditions: Iterable[Condition], fn: Function | None = None) -> bool:
    """Whether a part (a row of the index view) meets every condition; a field the part lacks fails it."""
    attrs = json.loads(row['attributes'] or '{}')
    for cond in conditions:
        key = cond.field.lower()
        if key in ('package', 'mfr', 'manufacturer', 'subcategory'):
            value: Any = row[key]
        else:
            found = attribute_value(attrs, cond.field, fn)
            if found is None:
                return False
            value = found[1]
        if not holds(value, cond):
            return False
    return True


# ---- Part 3: assembly method and package names ----

# The catalogue writes some package words in Chinese.
PACKAGE_WORDS = {
    '插件': 'THT',
    '弯插': 'THT right-angle',
    '卧贴': 'SMD horizontal',
    '交错脚': 'staggered',
    '直插': 'THT',
    '贴片': 'SMD',
    '立贴': 'SMD vertical',
    '侧插': 'THT side',
}
THT_PACKAGE = re.compile(
    r'(插件|弯插|直插|侧插|^DIP|^TO-92|^TO-220|^TO-247|^TO-3P|^SIP|^ZIP|THT|Plugin|^DO-41|^DO-15|'
    r'^DO-201|^DO-35|^R-6|^HC-49(?!.*SMD))',
    re.I,
)


def english_package(package: str) -> str:
    for word, english in PACKAGE_WORDS.items():
        package = package.replace(word, english)
    return package


def assembly(row: Mapping[str, Any]) -> str:
    """'SMD' or 'THT' (JLCPCB solders through-hole parts in a separate step, priced per joint), from the package and
    the mounting attributes; 'SMD' when nothing says through-hole."""
    if THT_PACKAGE.search(row['package'] or ''):
        return 'THT'
    attrs = json.loads(row['attributes'] or '{}')
    mount = ' '.join(str(attrs.get(k, '')) for k in ('Mounting Type', 'Mounting Style', 'Termination Style'))
    if re.search(r'through hole|plug-in|pc pin|dip|vertical welding', mount, re.I) and 'surface' not in mount.lower():
        return 'THT'
    return 'SMD'


# ---- Part 4: known footprints ----

CHIP_METRIC = {
    '01005': '0402',
    '0201': '0603',
    '0402': '1005',
    '0603': '1608',
    '0805': '2012',
    '1206': '3216',
    '1210': '3225',
    '1812': '4532',
    '2010': '5025',
    '2512': '6332',
}
# Packages with one KiCad standard footprint whatever the part (pad numbers still need the datasheet's pinout).
PACKAGES = {
    'SOT-23': 'Package_TO_SOT_SMD:SOT-23',
    'SOT-23-3': 'Package_TO_SOT_SMD:SOT-23',
    'SOT-23-3L': 'Package_TO_SOT_SMD:SOT-23',
    'SOT-23-5': 'Package_TO_SOT_SMD:SOT-23-5',
    'SOT-23-5L': 'Package_TO_SOT_SMD:SOT-23-5',
    'SOT-25': 'Package_TO_SOT_SMD:SOT-23-5',
    'TSOT-23-5': 'Package_TO_SOT_SMD:TSOT-23-5',
    'SOT-23-6': 'Package_TO_SOT_SMD:SOT-23-6',
    'SOT-23-6L': 'Package_TO_SOT_SMD:SOT-23-6',
    'SOT-26': 'Package_TO_SOT_SMD:SOT-23-6',
    'TSOT-23-6': 'Package_TO_SOT_SMD:TSOT-23-6',
    'SOT-23-8': 'Package_TO_SOT_SMD:SOT-23-8',
    'SOT-223': 'Package_TO_SOT_SMD:SOT-223-3_TabPin2',
    'SOT-223-3': 'Package_TO_SOT_SMD:SOT-223-3_TabPin2',
    'SOT-89': 'Package_TO_SOT_SMD:SOT-89-3',
    'SOT-89-3': 'Package_TO_SOT_SMD:SOT-89-3',
    'SOT-89-3L': 'Package_TO_SOT_SMD:SOT-89-3',
    'SOT-323': 'Package_TO_SOT_SMD:SOT-323_SC-70',
    'SC-70': 'Package_TO_SOT_SMD:SOT-323_SC-70',
    'SOT-353': 'Package_TO_SOT_SMD:SOT-353_SC-70-5',
    'SC-70-5': 'Package_TO_SOT_SMD:SOT-353_SC-70-5',
    'SOT-363': 'Package_TO_SOT_SMD:SOT-363_SC-70-6',
    'SC-70-6': 'Package_TO_SOT_SMD:SOT-363_SC-70-6',
    'SOT-523': 'Package_TO_SOT_SMD:SOT-523',
    'TO-252': 'Package_TO_SOT_SMD:TO-252-2',
    'TO-252-2': 'Package_TO_SOT_SMD:TO-252-2',
    'TO-252-2(DPAK)': 'Package_TO_SOT_SMD:TO-252-2',
    'DPAK': 'Package_TO_SOT_SMD:TO-252-2',
    'TO-220': 'Package_TO_SOT_THT:TO-220-3_Vertical',
    'TO-220-3': 'Package_TO_SOT_THT:TO-220-3_Vertical',
    'TO-92': 'Package_TO_SOT_THT:TO-92_Inline',
    'TO-92-3': 'Package_TO_SOT_THT:TO-92_Inline',
    'SOD-123': 'Diode_SMD:D_SOD-123',
    'SOD-123F': 'Diode_SMD:D_SOD-123F',
    'SOD-123FL': 'Diode_SMD:D_SOD-123F',
    'SOD-323': 'Diode_SMD:D_SOD-323',
    'SOD-323F': 'Diode_SMD:D_SOD-323F',
    'SOD-523': 'Diode_SMD:D_SOD-523',
    'SOD-923': 'Diode_SMD:D_SOD-923',
    'SMA': 'Diode_SMD:D_SMA',
    'SMA(DO-214AC)': 'Diode_SMD:D_SMA',
    'DO-214AC': 'Diode_SMD:D_SMA',
    'SMB': 'Diode_SMD:D_SMB',
    'SMB(DO-214AA)': 'Diode_SMD:D_SMB',
    'DO-214AA': 'Diode_SMD:D_SMB',
    'SMC': 'Diode_SMD:D_SMC',
    'SMC(DO-214AB)': 'Diode_SMD:D_SMC',
    'DO-214AB': 'Diode_SMD:D_SMC',
    'LL-34': 'Diode_SMD:D_MiniMELF',
    'MiniMELF': 'Diode_SMD:D_MiniMELF',
    'SOIC-8': 'Package_SO:SOIC-8_3.9x4.9mm_P1.27mm',
    'SOP-8': 'Package_SO:SOIC-8_3.9x4.9mm_P1.27mm',
    'SOIC-14': 'Package_SO:SOIC-14_3.9x8.7mm_P1.27mm',
    'SOP-14': 'Package_SO:SOIC-14_3.9x8.7mm_P1.27mm',
    'SOIC-16': 'Package_SO:SOIC-16_3.9x9.9mm_P1.27mm',
    'SOP-16': 'Package_SO:SOIC-16_3.9x9.9mm_P1.27mm',
    'TSSOP-8': 'Package_SO:TSSOP-8_4.4x3mm_P0.65mm',
    'TSSOP-14': 'Package_SO:TSSOP-14_4.4x5mm_P0.65mm',
    'TSSOP-16': 'Package_SO:TSSOP-16_4.4x5mm_P0.65mm',
    'TSSOP-20': 'Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm',
    'MSOP-8': 'Package_SO:MSOP-8_3x3mm_P0.65mm',
    'MSOP-10': 'Package_SO:MSOP-10_3x3mm_P0.5mm',
    'DIP-8': 'Package_DIP:DIP-8_W7.62mm',
    'DIP-14': 'Package_DIP:DIP-14_W7.62mm',
    'DIP-16': 'Package_DIP:DIP-16_W7.62mm',
}


@dataclass(frozen=True)
class Footprint:
    """A footprint pcbdc knows for a part: identity 'Library:Name', where it was found and how sure that is."""

    identity: str
    source: str  # project, library, kicad, kicad? (name not checked here), or '' for none
    path: str = ''
    note: str = ''

    def __str__(self) -> str:
        return f'{self.source}:{self.identity.split(":", 1)[-1]}' if self.source else '-'


def footprint_folders(project: Any = None) -> list[Path]:
    """Directories that hold footprints: the project's assets and its [assets] global entries (each searched for
    footprints/<Lib>.pretty and <Lib>/ folders), $PCBDC_ASSET_PATH and $KICAD*_FOOTPRINT_DIR."""
    if project is None:
        from pcbdc.project import Project

        try:
            project = Project.open()
        except (ValueError, OSError):  # outside a project: environment folders only
            project = None
    roots: list[Path] = []
    if project is not None:
        roots += [Path(project.assets), *map(Path, project.global_assets)]
    roots += [Path(p) for p in os.environ.get('PCBDC_ASSET_PATH', '').split(os.pathsep) if p]
    roots += [Path(v) for k, v in os.environ.items() if re.fullmatch(r'KICAD\d*_FOOTPRINT_DIR', k)]
    return [r for r in roots if r.is_dir()]


@lru_cache(maxsize=8)
def _library(roots: tuple[Path, ...]) -> tuple[dict[str, Path], bool]:
    """({'Library:Name': path} of every .kicad_mod under the roots, first root first; whether one of them is KiCad's
    own standard library, as opposed to a project's copies of a few of its footprints)."""
    found: dict[str, Path] = {}
    standard = False
    for root in roots:
        for base in (root, root / 'footprints'):
            if not base.is_dir():
                continue
            standard |= len(list((base / 'Resistor_SMD.pretty').glob('*.kicad_mod'))) >= 20  # KiCad's own, not copies
            for path in sorted(base.glob('*/*.kicad_mod')):
                found.setdefault(path.parent.name.removesuffix('.pretty') + ':' + path.stem, path)
            for path in sorted(base.glob('*/footprints/*/*.kicad_mod')):  # asset sets: assets/<set>/footprints/<Lib>/
                found.setdefault(path.parent.name.removesuffix('.pretty') + ':' + path.stem, path)
    return found, standard


def footprint_library(project: Any = None) -> tuple[dict[str, Path], bool]:
    """(every footprint in the folders of footprint_folders, whether KiCad's standard library is among them)."""
    return _library(tuple(footprint_folders(project)))


def _norm(text: str) -> str:
    return re.sub(r'[^A-Z0-9]', '', text.upper())


def package_footprint(package: str, family: str, attrs: Mapping[str, Any] | None = None) -> str | None:
    """The KiCad standard footprint name for a package of a function's family, or None."""
    package = (package or '').strip()
    if family in CHIP_FAMILIES and package in CHIP_METRIC:
        return f'{CHIP_FAMILIES[family]}_{package}_{CHIP_METRIC[package]}Metric'
    if family in ('HEADER', 'SOCKET'):
        attrs = attrs or {}
        pitch = quantity(attrs.get('Pitch', ''))
        layout = str(attrs.get('Pin Structure') or attrs.get('Holes Structure') or '')
        m = re.match(r'(\d+)\s*[xX*]\s*(\d+)', layout)
        if not pitch or not m:
            return None
        p = {2.54: '2.54', 2.0: '2.00', 1.27: '1.27'}.get(round(pitch[0], 2))
        if p is None or 'SMD' in package:
            return None
        style = 'Horizontal' if '弯插' in package else 'Vertical'
        kind = 'PinHeader' if family == 'HEADER' else 'PinSocket'
        return f'Connector_{kind}_{p}mm:{kind}_{int(m[1])}x{int(m[2]):02d}_P{p}mm_{style}'
    return PACKAGES.get(package)


def known_footprint(
    row: Mapping[str, Any],
    fn: Function | None = None,
    project: Any = None,
    library: tuple[Mapping[str, Path], bool] | None = None,
) -> Footprint:
    """The best footprint pcbdc knows for a part (see the module docstring for the order). `library` is the result
    of footprint_library()."""
    library, standard = footprint_library(project) if library is None else library
    mpn = _norm(row['mfr'] or '')
    attrs = json.loads(row['attributes'] or '{}')
    if len(mpn) >= 5:
        for identity, path in library.items():
            if mpn in _norm(identity.split(':', 1)[1]):
                inside_project = project is not None and Path(project.assets) in path.parents
                return Footprint(identity, 'project' if inside_project else 'kicad', str(path), 'by MPN')
    reviewed = _library_footprints().get(row['mfr'] or '')
    if reviewed:
        return Footprint(reviewed, 'library', note='pcbdc.library model')
    name = package_footprint(row['package'], fn.family if fn else '', attrs)
    if name is None and fn is None:
        for family in ('R', 'C'):  # a bare subcategory search: guess the family from the subcategory
            if (
                family == 'R'
                and 'resistor' in (row['subcategory'] or '').lower()
                or family == 'C'
                and 'capacitor' in (row['subcategory'] or '').lower()
            ):
                name = package_footprint(row['package'], family)
    if name is None:
        return Footprint('', '')
    if name in library:
        return Footprint(name, 'kicad', str(library[name]), 'by package')
    if not standard:
        return Footprint(name, 'kicad?', note="by package; KiCad's library is not among the footprint folders here")
    return Footprint('', '', note=f"{name} is not in KiCad's library")


@lru_cache(maxsize=1)
def _library_footprints() -> dict[str, str]:
    try:
        from pcbdc import library as lib

        return {r['mpn']: r['footprint'] for r in lib.parts() if r.get('mpn') and r.get('footprint')}
    except Exception:  # noqa: BLE001 - the reviewed library is optional here
        return {}


# ---- Part 5: the search ----

FOOTPRINT_RANK = {'project': 0, 'library': 0, 'kicad': 1, 'kicad?': 1, '': 2}


@dataclass
class Pick:
    row: Mapping[str, Any]
    function: str
    price: float | None
    assembly: str
    footprint: Footprint
    shown: dict[str, str]


def pick(
    con: sqlite3.Connection,
    names: str | Sequence[str],
    conditions: Sequence[str | Condition] = (),
    *,
    qty: int = 5,
    cls: str = 'any',
    min_stock: int = 100,
    max_price: float | None = None,
    assembly_method: str = 'any',
    footprint: str = 'any',
    sort: str = 'class',
    limit: int = 15,
    project: Any = None,
) -> list[Pick]:
    """Parts of one or more functions (comma-separated names, vocabulary or subcategory text) meeting the conditions.

    cls: any, econ (Basic or Preferred), basic, preferred, extended. assembly_method: any, smd, tht. footprint: any or
    known (only parts with a footprint pcbdc knows). sort: class (class, then known footprint, then price), price,
    stock. Prices are per piece at the order quantity for `qty` placements."""
    from pcbdc import jlc

    if isinstance(names, str):
        names = [n for n in names.split(',') if n.strip()]
    conds = [c if isinstance(c, Condition) else parse_condition(c) for c in conditions]
    library = footprint_library(project)
    out: list[Pick] = []
    for name in names:
        key, fn = function(name)
        where, args = [], []
        if fn.subcategories:
            where.append('p.subcategory IN (%s)' % ','.join('?' * len(fn.subcategories)))
            args += list(fn.subcategories)
        else:
            where.append('p.subcategory LIKE ?')
            args.append(f'%{name.strip()}%')
        if cls == 'econ':
            where.append("p.class IN ('Basic','Preferred')")
        elif cls in ('basic', 'preferred', 'extended'):
            where.append('p.class=?')
            args.append(cls.capitalize())
        where.append('p.stock>=?')
        args.append(min_stock)
        own = [parse_condition(r) for r in fn.require]
        rows = con.execute('SELECT * FROM v p WHERE ' + ' AND '.join(where), args).fetchall()
        for row in rows:
            if not matches(row, [*own, *conds], fn):
                continue
            how = assembly(row)
            if assembly_method != 'any' and how.lower() != assembly_method.lower():
                continue
            price = jlc.unit_price(row['price'], jlc.order_qty(row, qty)) if row['price'] else None
            if max_price is not None and (price is None or price > max_price):
                continue
            fp = known_footprint(row, fn if fn.subcategories else None, project, library)
            if footprint == 'known' and not fp.source:
                continue
            attrs = json.loads(row['attributes'] or '{}')
            shown = {}
            for alias in list(fn.aliases)[:4]:
                found = attribute_value(attrs, alias, fn)
                if found:
                    shown[alias] = str(found[1])
            for c in conds:
                found = attribute_value(attrs, c.field, fn)
                if found and c.field not in shown and c.field.lower() not in ('package', 'mfr'):
                    shown[c.field] = str(found[1])
            out.append(Pick(row, key, price, how, fp, shown))
    keys = {
        'class': lambda p: (jlc.CLASS_ORDER[p.row['class']], FOOTPRINT_RANK[p.footprint.source], p.price or 1e9),
        'price': lambda p: (p.price or 1e9, jlc.CLASS_ORDER[p.row['class']]),
        'stock': lambda p: (-p.row['stock'], jlc.CLASS_ORDER[p.row['class']]),
    }
    seen, unique = set(), []
    for p in sorted(out, key=keys[sort]):
        if p.row['lcsc'] not in seen:
            seen.add(p.row['lcsc'])
            unique.append(p)
    return unique[:limit]


def vocabulary() -> list[list[str]]:
    """One row per function: name, field aliases, required conditions and subcategories."""
    rows = []
    for name, fn in FUNCTIONS.items():
        syn = [s for s, k in SYNONYMS.items() if k == name]
        rows.append(
            [
                name + (f' ({", ".join(syn)})' if syn else ''),
                ', '.join(fn.aliases),
                ', '.join(fn.require) or fn.note,
                '; '.join(fn.subcategories),
            ]
        )
    return rows
