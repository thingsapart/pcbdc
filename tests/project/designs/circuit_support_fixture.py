"""Fixture of datasheet needs (pcbdc/circuit/support.py; docs/circuit/datasheets.md): a processor that asks for a
capacitor at each supply pin and a pull-up on its open-drain SDA, a regulator that asks for an input capacitor, an
inductor and an output capacitor at its feedback node (joined to the output by a net tie), and a sensor on the same
I2C bus with a pull-up need of its own. The needs come with the parts (Part.device), not with the board.

build(omit=(), values={}, cells=True): leave parts out, change part values, lay the processor's capacitors out in
a cell around it (C2 nearer pad 1 than C1 is, so binding by geometry pairs them crosswise)."""
from pathlib import Path

from pcbdc.board import At, Board, Pin
from pcbdc.circuit import Evidence, bypass, capacitor, ic, link, port, pull, resistor, series
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup


def ev(mpn):
    return Evidence('Maker', mpn, 'fixture', source=f'{mpn} datasheet: pinning, supply section',
                    reviewed='fixture 2026-12-01', checked=('pads', 'electrical'))


MCU = Part('MCU-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(
    dict(vdd=port((1, 2), 'supply'), gnd=port(3, 'ground'), sda=port(4, 'open_drain', vol=(0.4, 3e-3))), evidence=ev('MCU-1'),
).needing(
    bypass('vdd', to='gnd', farads=(80e-9, None), name='vdd', within_mm=6.0, source='MCU-1 datasheet 6.1: 100 nF at each VDD pin'),
    pull('sda', to='vdd', ohms=(1100, None), name='sda', source='MCU-1 datasheet 7.2: IOL 3 mA at 0.4 V from 3.6 V'),
))
BUCK = Part('BUCK-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(
    dict(vin=port(1, 'supply'), lx=port(2, 'analog'), fb=port(3, 'analog'), gnd=port(4, 'ground')), evidence=ev('BUCK-1'),
).needing(
    bypass('vin', to='gnd', farads=(4.7e-6, None), name='cin', source='BUCK-1 datasheet 8.2: CIN at least 4.7 uF'),
    series('lx', 'fb', kind='link', value=(2.64e-6, 3.96e-6), props=dict(ohms=(None, 0.25), i_max=(1.5, None)), name='lx',
           unless=('fb', 'gnd'), within_mm=8.0, source='BUCK-1 datasheet 8.2: 3.3 uH +-20 %, DCR <= 250 mohm, Isat >= 1.5 A'),
    bypass('fb', to='gnd', farads=(3.76e-6, 5.64e-6), name='cout', unless=('fb', 'gnd'), beside='lx', within_mm=8.0,
           source='BUCK-1 datasheet 8.2: COUT 4.7 uF +-20 % at the inductor output'),
))
SENSOR = Part('SENSOR-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(
    dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), sda=port(3, 'open_drain', vol=(0.4, 3e-3))), evidence=ev('SENSOR-1'),
).needing(pull('sda', to='vdd', ohms=(1100, None), name='sda', source='SENSOR-1 datasheet 5: IOL 3 mA at 0.4 V')))
INDUCTOR = link(henries=3.3e-6, ohms=0.1, i_max=2.0, evidence=ev('IND-1'))


def passive(kind, value):
    return Part(value, 'Interop:Quad', (1, 2), kind=kind, untyped=(1, 2))


def build(omit=(), values=None, cells=True):
    values = dict(values or {})
    board = Board('circuit_support_fixture', outline=Outline(((0, 0), (60, 0), (60, 40), (0, 40))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('GND', '3V3', 'LX', 'FB', 'VOUT', 'SDA')}
    spots = iter(At(6 + 8 * (i % 7), 6 + 8 * (i // 7)) for i in range(28))
    board.add(MCU, 'U1', At(10, 10), 'mcu').pins(**{'1': n['3V3'], '2': n['3V3'], '3': n['GND'], '4': n['SDA']})
    board.add(BUCK, 'U2', next(spots), 'power').pins(**{'1': n['3V3'], '2': n['LX'], '3': n['FB'], '4': n['GND']})
    board.add(SENSOR, 'U3', next(spots), 'sensor').pins(**{'1': n['3V3'], '2': n['GND'], '3': n['SDA'], '4': None})
    parts = dict(C1=('capacitor', '100nF', '3V3', 'GND'), C2=('capacitor', '100nF', '3V3', 'GND'),
                 C3=('capacitor', '4.7uF', '3V3', 'GND'), C4=('capacitor', '4.7uF', 'VOUT', 'GND'),
                 L1=(None, '3.3uH', 'LX', 'VOUT'), R1=('resistor', '4.7k', 'SDA', '3V3'))
    for ref, (kind, value, a, b) in parts.items():
        if ref not in omit:
            board.add(passive(kind, values.get(ref, value)), ref, next(spots), 'support').pins(**{'1': n[a], '2': n[b]})
    pins = {'1': Pin('1'), '2': Pin('2')}
    board.part('NT1', 'net tie', 'Interop:Quad', pins, next(spots), 'power').pins(**{'1': n['VOUT'], '2': n['FB']})
    board.device('NT1', link(ohms=0.0))
    if 'L1' not in omit:
        board.device('L1', INDUCTOR)
    for ref, mpn in (('U1', 'MCU-1'), ('U2', 'BUCK-1'), ('U3', 'SENSOR-1'), ('L1', 'IND-1')):
        if ref not in omit:
            board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    slots = {ref: at for ref, at in (('C2', (-3.0, -1.5, 0)), ('C1', (3.0, 4.5, 0))) if ref not in omit}
    if cells and slots:
        board.cell('U1', slots, reason='processor bypass capacitors at its pins')
    return board
