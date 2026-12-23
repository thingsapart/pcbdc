# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A small library of reviewed part models: exact parts with their pads by role, the evidence they were compared
against, and what their datasheet asks for around them (needs: pcbdc.circuit.support).

A part from here is a pcbdc.functions.Part that carries its device model, so a board that fits it is checked for
the part's needs (one requirement circuit:support:REF:NAME each) without writing anything. The board still declares
what it fits (board.sourcing: the evidence holds for that exact part number only) and chooses the providers.

    from pcbdc import library

    mcu = board.add(library.part('RP2350B'), 'U1', At(20, 20), 'mcu')       # needs: vreg.cin, vreg.lx, iovdd, ...
    board.sourcing('U1', manufacturer='Raspberry Pi', mpn='RP2350B')
    board.add(library.part('CL05A475MP5NRNC'), 'C1', At(24, 20), 'mcu')     # a 4.7 uF with its rated data
    for row in library.parts():                                             # what is here, without reading the source
        print(row['name'], row['review'])

Distances: a datasheet says "close to the pin" without a number, so no model here carries one (`within_mm`). A
board states its own acceptance limit with part(name, within={need: mm}, basis='...'), and the source of each need
then says whose number it is. Levels follow the document's words: 'must' (Hard) where it says must or calls a
section strict, 'should' (Soft) for should, recommended and values shown only in a figure.

What "reviewed" means here: the evidence names who compared the model with the cited datasheet, and which claims
(pads, electrical) were compared. The models below were compared section by section by an AI agent and are not yet
signed off by a person; that is recorded in each evidence, and a board can see it in its review report.

Parts
  1. Evidence: the documents the models were compared with
  2. Processor: RP2350B / RP2354B (QFN-80)
  3. Power and USB: AP22653W6-7 current-limited switch, FUSB303BTMX Type-C port controller
  4. Passives: Samsung MLCCs, 3.3 uH power inductors
  5. Lookup: part, device, parts, table
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from pcbdc.board import DesignError
from pcbdc.circuit import Device, Evidence, bypass, capacitor, ic, link, port, pull, series
from pcbdc.circuit.graph import si
from pcbdc.circuit.support import describe
from pcbdc.functions import Part

__all__ = ['device', 'part', 'parts', 'table']

# ---- Part 1: evidence ----

AGENT = 'AI agent 2026-12-01, datasheet compared section by section; not signed off by a person'

RP2350_DOC = (
    'Raspberry Pi, RP2350 Datasheet (copy dated 2026-11-19, sha256 b048edd5), '
    'https://datasheets.raspberrypi.com/rp2350/rp2350-datasheet.pdf'
)
EV_RP2350B = Evidence(
    'Raspberry Pi',
    'RP2354B',
    'QFN-80',
    lcsc=('C39843328',),
    source=f'{RP2350_DOC}: pads 1.2.1.2 figure 3; supplies 6.1.1-6.1.7; regulator 6.3.7 figures 22-24, 6.3.8 '
    '(layout and component values, "must be strictly followed")',
    reviewed=AGENT,
    checked=('pads', 'electrical'),
)
EV_RP2350B = EV_RP2350B.also(
    'RP2350B',
    source=f'{EV_RP2350B.source}; the same die and pads without flash',
    reviewed=AGENT,
    checked=('pads', 'electrical'),
)
EV_AP22653 = Evidence(
    'Diodes Incorporated',
    'AP22653W6-7',
    'SOT-26',
    lcsc=('C2158037',),
    source='Diodes Incorporated, AP22652/AP22653/AP22652A/AP22653A datasheet DS41186 Rev. 4-2 (copy dated '
    '2024-10-23, sha256 b4b0d9ed; Rev. 5-2 of March 2026 gives the same figures), '
    'https://jlcpcb.com/partdetail/C2158037: pin table p.2 (SOT26: IN 1, GND 2, EN 3, FAULT 4, '
    'ILIM 5, OUT 6), recommended operating conditions (RLIM 10-210 kohm, CIN 0.1 uF), p.5 RDS(on) '
    '135 mohm max to 85 C, reverse leakage 1 uA max when disabled, EN leakage 2 uA max, p.6 FAULT off current 1 uA max, '
    'p.10 application information (reverse current); the p.5, p.6 and p.10 figures compared by an AI agent 2026-12-21',
    reviewed=AGENT,
    checked=('pads', 'electrical'),
)
EV_FUSB303B = Evidence(
    'onsemi',
    'FUSB303BTMX',
    'X2QFN-12',
    lcsc=('C895444',),
    source='onsemi, FUSB303B/D datasheet (copy dated 2022-04-20, sha256 82be508e), '
    'https://jlcpcb.com/partdetail/C895444: table 1 pins (SDA/OUT1 7, SCL/OUT2 8 open drain, GND 10, VDD 12), '
    'I2C interface pins (IOLSDA 20 mA at VOLSDA 0.4 V, VDD 3.0-5.5 V)',
    reviewed=AGENT,
    checked=('pads', 'electrical'),
)
MLCC_DOC = (
    'Samsung Electro-Mechanics, general MLCC catalogue (November 2015, sha256 96baebe4), '
    'https://www.lcsc.com/datasheet/C23733.pdf: part-number system (dielectric A X5R, B X7R; tolerance K +-10 %, '
    'M +-20 %; voltage O 16 V, P 10 V, A 25 V) and the standard-capacitor table; no ESR or ESL is given'
)

# ---- Part 2: processor ----

S = '§'
EXTERNAL_CORE = ('vreg_fb', 'gnd')  # figure 24: VREG_FB tied to ground when DVDD comes from outside
RP2350B = ic(
    dict(
        iovdd=port((5, 15, 24, 29, 41, 50, 60, 76), 'supply'),
        dvdd=port((10, 32, 51), 'supply'),
        adc_avdd=port(59, 'supply'),
        vreg_avdd=port(61, 'supply'),
        vreg_pgnd=port(62, 'ground'),
        vreg_lx=port(63, 'analog'),
        vreg_vin=port(64, 'supply'),
        vreg_fb=port(65, 'analog'),
        usb_otp_vdd=port(68, 'supply'),
        qspi_iovdd=port(69, 'supply'),
        gnd=port(81, 'ground'),
    ),
    evidence=EV_RP2350B,
).needing(
    bypass('vreg_vin', to='gnd', farads=(4.7e-6, None), props=dict(esr_ohms=(None, 0.05)), name='vreg.cin',
           source=f'{S}6.1.6 4.7 uF close to VREG_VIN; {S}6.3.8.2 CIN at least 4.7 uF, parasitic R <= 50 mohm'),
    bypass('vreg_fb', to='vreg_pgnd', farads=(3.76e-6, 5.64e-6), props=dict(esr_ohms=(None, 0.25), esl_henries=(None, 6e-9)),
           name='vreg.cout', unless=EXTERNAL_CORE, beside='vreg.lx',
           source=f'{S}6.3.8.1 FB fed from the output of COUT, COUT as close to the pins as practically possible, '
           f'figure 26 at the inductor output; {S}6.3.8.2 4.7 uF +-20 %, <= 250 mohm, <= 6 nH'),
    series('vreg_lx', 'vreg_fb', kind='link', value=(2.64e-6, 3.96e-6), props=dict(ohms=(None, 0.25), i_max=(1.5, None)),
           name='vreg.lx', unless=EXTERNAL_CORE,
           source=f'{S}6.3.8.2 LX fully shielded, 3.3 uH +-20 %, DCR <= 250 mohm, Isat >= 1.5 A, polarity marked '
           '(shield and polarity mark are not checked)'),
    bypass('vreg_avdd', to='gnd', farads=(3.76e-6, 5.64e-6), name='vreg.cfilt',
           source=f'{S}6.3.8.1 VREG_AVDD must be RC filtered as in figure 25; figure 22 CFILT 4.7 uF (the +-20 % band '
           'is assumed: the figures give no tolerance)'),
    series('vreg_vin', 'vreg_avdd', kind='resistor', value=(31.35, 34.65), name='vreg.rfilt',
           source=f'{S}6.3.8.1 and figure 22 (VREG_VIN and VREG_AVDD from one 3.3 V supply): RFILT 33 ohm (the +-5 % '
           'band is assumed); separate supplies (figure 23) need none, and this model does not describe them'),
    bypass(('10', '51'), to='gnd', farads=(100e-9, None), name='dvdd.near', own=False, unless=EXTERNAL_CORE, level='should',
           source=f'{S}6.1.3 the two DVDD pins nearest the regulator (QFN-80: 51 east, 10 west) 100 nF close to the pins'),
    bypass('32', to='gnd', farads=(3.76e-6, None), name='dvdd.far', unless=EXTERNAL_CORE, level='should',
           source=f'{S}6.1.3 the DVDD pin furthest from the regulator 4.7 uF close to the pin (QFN-80: pad 32, south '
           f'edge, as {S}6.3.8.1 places it for QFN-60); the -20 % band is assumed'),
    bypass('usb_otp_vdd', to='gnd', farads=(100e-9, None), name='usb_otp', own=False, level='should',
           source=f'{S}6.1.4 USB_OTP_VDD 100 nF close to the pin'),
    bypass('adc_avdd', to='gnd', farads=(100e-9, None), name='adc_avdd', own=False, level='should',
           source=f'{S}6.1.5 ADC_AVDD 100 nF close to the pin'),
    bypass(('iovdd', 'qspi_iovdd'), to='gnd', farads=(100e-9, None), name='iovdd', own=False, level='should',
           source=f'{S}6.1.1-6.1.2 give no value: 100 nF per pin is the Raspberry Pi minimal design, which was not '
           'part of this review'),
)  # fmt: skip

# ---- Part 3: power and USB ----

# IN and OUT are joined both ways while EN is high: reverse current is then only limited (0.32 A typical), never cut
# off. Low blocks both ways.
AP22653 = ic(
    dict(
        vin=port(1, 'supply', abs_max=6.0),
        gnd=port(2, 'ground'),
        en=port(3, 'input', vih=1.5, vil=0.4, leak_ua=2.0, abs_max=6.0),
        fault=port(4, 'open_drain', vol=(0.18, 0.001), leak_ua=1.0, abs_max=6.0),
        ilim=port(5, 'analog', abs_max=6.0),
        out=port(6, 'supply', abs_max=6.0),
    ),
    passes=[dict(a='vin', b='out', control='en', active='high', ohms=0.135)],
    evidence=EV_AP22653,
).needing(
    bypass('vin', to='gnd', farads=(0.1e-6, None), name='cin',
           source='DS41186 pin table: IN, connect a 0.1 uF or greater ceramic capacitor from IN to GND as close to the '
           'IC as possible'),
    bypass('out', to='gnd', farads=(0.1e-6, None), each=False, name='cout', level='should',
           source='DS41186 pin table: OUT, connect a 0.1 uF bypass capacitor and a high-value capacitor to GND close '
           'to the IC (how much bulk a USB port needs is a board decision)'),
    pull('ilim', to='gnd', ohms=(10e3, 210e3), name='rlim', level='should',
         source='DS41186 recommended operating conditions and application information: 1 % RLIM 10-210 kohm (the '
         "limit curves stop there); the current limit it sets is the board's check"),
)  # fmt: skip

FUSB303B = ic(
    dict(sda=port(7, 'open_drain'), scl=port(8, 'open_drain'), gnd=port(10, 'ground'), vdd=port(12, 'supply')),
    evidence=EV_FUSB303B,
).needing(
    *(pull(pin, to='vdd', ohms=(255, None), name=f'{pin}.pull', when=pin,
           source='FUSB303B/D table 1: SDA/OUT1, SCL/OUT2 open drain; IOLSDA 20 mA at 0.4 V: at least '
           '(5.5 - 0.4) V / 20 mA = 255 ohm to VDD (5.5 V: the largest VDD the datasheet allows)')
      for pin in ('sda', 'scl')),
)  # fmt: skip

# ---- Part 4: passives ----
# Farads and ohms of a capacitor come from the part's value; the model adds what the catalogue states per part
# number (tolerance, rated voltage). The catalogue gives no ESR or ESL, so a need that bounds them stays
# unverified until a maker figure or a measurement is added to the model and its evidence.


def _mlcc(mpn: str, lcsc: str, size: str, tol: float, volts: float) -> Device:
    ev = Evidence('Samsung Electro-Mechanics', mpn, size, lcsc=(lcsc,), reviewed=AGENT, checked=('electrical',),
                  source=f'{MLCC_DOC}; {mpn[:-1]}')  # fmt: skip
    return capacitor(tol=tol, v_rated=volts, evidence=ev)


EV_APS201610 = Evidence(
    'Coilank',
    'APS201610M3R3F',
    '2016',
    lcsc=('C48783272',),
    reviewed=AGENT,
    checked=('electrical',),
    source='Coilank, APS-F series molding power inductors (no revision or date on the copy, sha256 b15c7cb6), '
    'https://www.lcsc.com/datasheet/C48783272.pdf: APS201610M3R3F 3.3 uH +-20 % at 1 MHz, DCR 250 mohm max, Irms '
    '1.9 A typ, Isat 3.2 A typ (L down 40 %; a typical, no minimum is given); molded metal-dust core; no shield or '
    'polarity mark stated (RP2350 6.3.8.2 asks for both)',
)
EV_AOTA = Evidence(
    'Abracon',
    'AOTA-B201610S3R3-101-T',
    '2016',
    lcsc=('C42411119',),
    reviewed=AGENT,
    checked=('electrical',),
    source='Abracon, AOTA-B201610S3R3-101-T datasheet (copy dated 2024-09-16, sha256 b15dcb32), '
    'https://www.lcsc.com/datasheet/C42411119.pdf: 3.3 uH +-20 % (M) at 1 MHz, SRF 21 MHz min, DCR 115 typ / 140 '
    'mohm max, Isat 2.8 / 2.4 A (the lower taken), Irms 2.3 / 2.1 A; shielded construction; white polarity dot '
    '(RP2350 6.3.8.2 names this part)',
)


# ---- Part 5: lookup ----


@dataclass(frozen=True)
class Entry:
    """One exact part: the value and footprint a board fits it with, its pads, its device model."""

    what: str  # one line: what the part is
    value: str
    footprint: str | None  # a KiCad library footprint; None: the board names its own
    pads: tuple[str, ...]
    device: Device
    kind: str | None = None  # 'capacitor', 'inductor' for a two-pad part, as Part.kind


def _pads(count: int) -> tuple[str, ...]:
    return tuple(str(pad) for pad in range(1, count + 1))


QFN80 = 'Package_DFN_QFN:QFN-80-1EP_10x10mm_P0.4mm_EP3.4x3.4mm'
ENTRIES: dict[str, Entry] = {
    'RP2350B': Entry('microcontroller, internal core regulator, external flash', 'RP2350B', QFN80, _pads(81), RP2350B),
    'RP2354B': Entry('RP2350B with 2 MB flash in the package', 'RP2354B', QFN80, _pads(81), RP2350B),
    'AP22653W6-7': Entry(
        'current-limited power switch, limit set by RLIM',
        'AP22653W6-7',
        'Package_TO_SOT_SMD:SOT-23-6',
        _pads(6),
        AP22653,
    ),
    'FUSB303BTMX': Entry('USB Type-C port controller, I2C or pin mode', 'FUSB303BTMX', None, _pads(12), FUSB303B),
    'CL05B104KO5NNNC': Entry(
        '100 nF X7R 16 V 0402',
        '100nF',
        'Capacitor_SMD:C_0402_1005Metric',
        _pads(2),
        _mlcc('CL05B104KO5NNNC', 'C1525', '0402', 0.10, 16),
        'capacitor',
    ),
    'CL05A105KA5NQNC': Entry(
        '1 uF X5R 25 V 0402',
        '1uF',
        'Capacitor_SMD:C_0402_1005Metric',
        _pads(2),
        _mlcc('CL05A105KA5NQNC', 'C52923', '0402', 0.10, 25),
        'capacitor',
    ),
    'CL05A475MP5NRNC': Entry(
        '4.7 uF X5R 10 V 0402',
        '4.7uF',
        'Capacitor_SMD:C_0402_1005Metric',
        _pads(2),
        _mlcc('CL05A475MP5NRNC', 'C23733', '0402', 0.20, 10),
        'capacitor',
    ),
    'CL21A226MAQNNNE': Entry(
        '22 uF X5R 25 V 0805',
        '22uF',
        'Capacitor_SMD:C_0805_2012Metric',
        _pads(2),
        _mlcc('CL21A226MAQNNNE', 'C45783', '0805', 0.20, 25),
        'capacitor',
    ),
    'APS201610M3R3F': Entry(
        '3.3 uH power inductor 2016, molded, no polarity mark stated',
        '3.3uH',
        None,
        _pads(2),
        link(henries=3.3e-6, ohms=0.25, i_max=3.2, evidence=EV_APS201610),
        'inductor',
    ),
    'AOTA-B201610S3R3-101-T': Entry(
        '3.3 uH shielded power inductor 2016, polarity dot',
        '3.3uH',
        'Inductor_SMD:L_Abracon_AOTA-B201610S',
        _pads(2),
        link(henries=3.3e-6, ohms=0.14, i_max=2.4, evidence=EV_AOTA),
        'inductor',
    ),
}


def _entry(name: str) -> Entry:
    if name not in ENTRIES:
        raise DesignError(f'library: no part {name!r}; the library has {", ".join(ENTRIES)}')
    return ENTRIES[name]


def device(name: str, *, within: Mapping[str, float] | None = None, basis: str = '') -> Device:
    """The device model of a part by its exact part number. within: {need name: mm}, the distance (pad centres)
    within which each named need's provider must sit, with `basis` saying whose limit it is (required with it)."""
    model = _entry(name).device
    if not within:
        return model
    names = {need['name'] for need in model.needs}
    unknown = sorted(set(within) - names)
    if unknown or not basis:
        raise DesignError(f'library {name}: within needs a basis and names among {sorted(names)}, not {unknown}')
    needs = tuple(
        dict(
            need,
            within_mm=float(within[need['name']]),
            source=f'{need["source"]}; {within[need["name"]]:g} mm: {basis}',
        )
        if need['name'] in within
        else need
        for need in model.needs
    )
    return replace(model, needs=needs)


def part(
    name: str, *, footprint: str | None = None, within: Mapping[str, float] | None = None, basis: str = ''
) -> Part:
    """A pcbdc.functions.Part for board.add: the library's value, footprint (or `footprint`), every pad untyped (the
    board binds them), and the device model with its needs; within and basis as for device()."""
    entry = _entry(name)
    chosen = footprint or entry.footprint
    if not chosen:
        raise DesignError(f'library {name}: pcbdc names no footprint for this package; give footprint=')
    model = device(name, within=within, basis=basis)
    evidence = model.evidence
    found = evidence.entry({'mpn': name}) or evidence
    return Part(
        entry.value, chosen, entry.pads, untyped=entry.pads, kind=entry.kind, device=model, reviewed=found,
        manufacturer=found.manufacturer, mpn=name, lcsc=found.lcsc[0] if found.lcsc else '',
    )  # fmt: skip


def parts() -> list[dict[str, Any]]:
    """What the library holds, one row per exact part: name, maker, mpn, package, lcsc, what it is, footprint,
    needs (each in words with its level), limits (what the model states) and its review state."""
    rows = []
    for name, entry in ENTRIES.items():
        found = entry.device.evidence.entry({'mpn': name})
        rows.append(
            dict(
                name=name,
                maker=found.manufacturer,
                mpn=found.mpn,
                package=found.package,
                lcsc=list(found.lcsc),
                what=entry.what,
                footprint=entry.footprint,
                needs=[f'{need["name"]} ({need["level"]}): {describe(need)}' for need in entry.device.needs],
                limits=_limits(entry.device),
                review=_review(found),
            )
        )
    return rows


def table() -> str:
    """parts() as a Markdown table, as docs/library.md shows it."""
    lines = ['| Part | Maker | Is | Needs | States | Review |', '|---|---|---|---|---|---|']
    for row in parts():
        needs = ', '.join(need.split(':')[0] for need in row['needs']) or '-'
        lines.append(
            f'| {row["name"]} | {row["maker"]} | {row["what"]} | {needs} | {", ".join(row["limits"]) or "-"} '
            f'| {row["review"]} |'
        )
    return '\n'.join(lines)


def _limits(model: Device) -> list[str]:
    """What a model states beyond its pads: port limits of a chip, value data of a passive."""
    if model.kind == 'ic':
        return [
            f'{port} {key} {_limit(key, value)}'
            for port, limits in model.props['ports'].items()
            for key, value in limits.items()
            if key != 'character'
        ] + [_path(p) for p in model.props.get('passes', ())]
    units = dict(tol='', v_rated='V', henries='H', ohms='ohm', i_max='A')
    return [
        f'{key} {value:g}' if key == 'tol' else f'{key} {si(value, units[key])}'
        for key, value in model.props.items()
        if key in units and isinstance(value, (int, float))
    ]


def _path(found):
    """An internal path of a chip in words: 'vin to out 135 mohm while en is high'."""
    ohms = '' if found.get('ohms') is None else f' {si(found["ohms"], "ohm")}'
    when = f' while {found["control"]} is {found.get("active", "high")}' if found.get('control') else ''
    return f'{found["a"]} to {found["b"]}{ohms}{when}'


def _limit(key, value):
    """A port limit in words: '6 V', '0.18 V at 1 mA'."""
    if key == 'leak_ua':
        return f'{value:g} uA'
    unit = dict(vih='V', vil='V', abs_max='V', i_max='A', i_short='A', c_in='F').get(key)
    if key in ('voh', 'vol') and isinstance(value, (list, tuple)):
        return f'{si(value[0], "V")} at {si(value[1], "A")}'
    return si(value, unit) if unit and isinstance(value, (int, float)) else str(value)


def _review(found: Evidence) -> str:
    if not found.reviewed:
        return 'not reviewed'
    return f'{", ".join(found.checked)} checked by {found.reviewed}'
