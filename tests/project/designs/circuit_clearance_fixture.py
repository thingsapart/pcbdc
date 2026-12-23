"""Clearance fixture (docs/circuit/internals.md, section 8): a strip under a cover on the front that grants 0.8 mm,
with a chip whose height is in its device model, a capacitor placed in a region that meets the strip, a connector
with its own allowance and a capacitor placed near a part elsewhere (its position is not fixed); a tall part
outside the strip and one under it on the back; and a region on the back that no part can lie in."""
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, ic, port
from pcbdc.board import At, InRegion, Near, Pin
from pcbdc.physical import Fabrication, Outline, PackageGeometry, Stackup, rectangle

EV_CHIP = Evidence('Maker', 'CHIP-1', 'LGA-4', source='datasheet: pinning and package drawing', reviewed='fixture 2026-11-23',
                   checked=('pads', 'mechanical'), lcsc=('C2001',))
CHIP = ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground')), evidence=EV_CHIP, height_mm=(0.6, 0.7))
STRIP = (52, 15.3, 78, 19)


def build(allow=True):
    board = Board('circuit_clearance_fixture', outline=Outline(((0, 0), (90, 0), (90, 30), (0, 30))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    vdd, gnd = board.net('VDD'), board.net('GND')

    def add(ref, value, at, height=None, side='F'):
        board.part(ref, value, 'Interop:Quad', {'1': Pin('1'), '2': Pin('2')}, at, 'fixture', side=side).pins(**{'1': vdd, '2': gnd})
        if height:
            board.geometry(ref, PackageGeometry(rectangle(-1, -1, 1, 1), height_mm=height, source='fixture drawing'))

    add('U1', 'chip', At(56, 17))                               # in the strip: height from the device model
    add('C1', '100nF', InRegion((50, 10, 60, 16)), 0.5)         # a placement region that meets the strip
    add('J1', 'FFC', At(70, 17), 1.0)                           # in the strip, with its own allowance
    add('C3', '1uF', Near('U2', ((2, 0),)), 0.5)                # position not fixed by the source: can lie anywhere
    add('U2', 'module', At(20, 10), 2.0)                        # tall, outside the strip
    add('U3', 'inductor', At(60, 17), 1.5, side='B')            # tall, under the strip on the other side
    add('C2', '10uF', InRegion((5, 5, 30, 12)))                 # no height, in a region that does not meet the strip
    board.device('U1', CHIP)
    board.sourcing('U1', manufacturer='Maker', mpn='CHIP-1')
    board.sourcing('J1', manufacturer='Maker', mpn='FFC-10')
    board.circuit.clearance('display-strip', rect=STRIP, side='F', max_height_mm=0.8, reason='parts under the cover glass',
                            allow={'J1': 1.0} if allow else None)
    board.circuit.clearance('cell', polygon=((40, 2), (50, 2), (50, 12), (44, 12)), side='B', max_height_mm=1.0, reason='the cell lies on the back')
    return board
