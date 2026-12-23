"""Fixture of the parts library (pcbdc/library.py; docs/library.md): an RP2350B with its core regulator (inductor,
input, output and filter parts), its decoupling, and an AP22653 current-limited switch it enables. Every chip and
capacitor comes from the library, so the datasheet needs arrive with the parts. Footprints are stand-ins
(assets/library_fixture): the library's own names are KiCad library footprints this test project does not carry.

build(omit=(), values={}): leave parts out, change part values."""
from pathlib import Path

from pcbdc import library
from pcbdc.board import At, Board
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup

MCU_RAILS = {**dict.fromkeys(('5', '15', '24', '29', '41', '50', '59', '60', '64', '68', '69', '76'), '3V3'),
             **dict.fromkeys(('10', '32', '51', '65'), 'DVDD'), '61': 'AVDD', '62': 'GND', '63': 'LX', '81': 'GND',
             '1': 'EN'}
# ref: (library part or (kind, value), net of pad 1, net of pad 2, position)
SUPPORT = dict(
    C_IN=('CL05A475MP5NRNC', '3V3', 'GND', (22.6, 12.5)),
    L1=('AOTA-B201610S3R3-101-T', 'LX', 'DVDD', (30, 12)),
    C_OUT=('CL05A475MP5NRNC', 'DVDD', 'GND', (30, 18)),
    C_DVDD=('CL05A475MP5NRNC', 'DVDD', 'GND', (18, 28)),
    C_DN=('CL05B104KO5NNNC', 'DVDD', 'GND', (12, 20)),
    C_IO=('CL05B104KO5NNNC', '3V3', 'GND', (12, 14)),
    C_FILT=('CL05A475MP5NRNC', 'AVDD', 'GND', (36, 12)),
    R_FILT=(('resistor', '33'), '3V3', 'AVDD', (36, 18)),
    C_SW_IN=('CL05B104KO5NNNC', '5V', 'GND', (44, 24)),
    C_SW_OUT=('CL21A226MAQNNNE', 'VBUS', 'GND', (50, 30)),
    R_LIM=(('resistor', '51k'), 'ILIM', 'GND', (44, 30)),
)


def build(omit=(), values=None):
    values = dict(values or {})
    board = Board('library_fixture', outline=Outline(((0, 0), (60, 0), (60, 40), (0, 40))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints').footprints_from('assets/library_fixture')
    n = {name: board.net(name) for name in ('GND', '3V3', '5V', 'DVDD', 'LX', 'AVDD', 'EN', 'ILIM', 'VBUS')}
    mcu = library.part('RP2350B', within={'vreg.cin': 3.0}, basis='fixture limit')
    board.add(mcu, 'U1', At(20, 20), 'mcu', footprint='Interop:QFN80').pins(
        **{pad: n[MCU_RAILS[pad]] if pad in MCU_RAILS else None for pad in mcu.pads})
    board.add(library.part('AP22653W6-7'), 'U2', At(44, 18), 'power', footprint='Interop:Six').pins(
        **{'1': n['5V'], '2': n['GND'], '3': n['EN'], '4': None, '5': n['ILIM'], '6': n['VBUS']})
    fitted = {'U1': 'RP2350B', 'U2': 'AP22653W6-7'}
    for ref, (source, a, b, xy) in SUPPORT.items():
        if ref in omit:
            continue
        if isinstance(source, str):
            part, fitted[ref] = library.part(source), source
        else:
            part = Part(source[1], 'Interop:Quad', (1, 2), kind=source[0], untyped=(1, 2))
        board.add(part, ref, At(*xy), 'support', value=values.get(ref), footprint='Interop:Quad').pins(
            **{'1': n[a], '2': n[b]})
    for ref, mpn in fitted.items():
        board.sourcing(ref, manufacturer=library.device(mpn).evidence.manufacturer, mpn=mpn)
    return board
