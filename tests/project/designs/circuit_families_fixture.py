"""Fixture of the further contract families (docs/circuit/internals.md, section 5 catalogue): two sources OR-ed
through diodes, an ideal-diode FET, a single-FET level shifter, a relay coil with its flyback diode, a suppressor
on the USB supply, a reset RC, a regulator with its feedback divider and decoupling, a series-terminated clock, a
crystal with its load capacitors, a UART line, an I2C bus and a test point."""
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, connector, crystal, diode, ic, nmos, pmos, port, regulator, tvs
from pcbdc.functions import Part
from pcbdc.board import At, Pin
from pcbdc.physical import Fabrication, Outline, Stackup


def ev(mpn):
    return Evidence('Maker', mpn, 'fixture', source='datasheet: pinning and limits', reviewed='fixture 2026-11-23', checked=('pads', 'electrical'))


IO = dict(vih=2.0, vil=0.8, abs_max=3.6)
OUT = dict(voh=(2.4, 4e-3), vol=(0.4, 4e-3), abs_max=3.6)
DEVICES = dict(
    D1=diode(a=1, k=2, style='schottky', evidence=ev('SCHOTTKY-1')), D2=diode(a=1, k=2, style='schottky', evidence=ev('SCHOTTKY-1')),
    Q1=pmos(g=1, s=2, d=3, evidence=ev('PFET-1')), Q2=nmos(g=1, s=2, d=3, evidence=ev('NFET-1')), Q3=nmos(g=1, s=2, d=3, evidence=ev('NFET-1')),
    D3=diode(a=1, k=2, evidence=ev('DIODE-1')), D4=tvs(a=2, k=1, v_r=6.0, v_clamp=11.0, evidence=ev('TVS-1')),
    U1=regulator(dict(vin=port(1, 'supply', abs_max=16), gnd=port(2, 'ground'), out=port(3, 'supply'), fb=port(4, 'input')),
                 feedback='fb', vref=0.6, evidence=ev('BUCK-1')),
    U4=ic(dict(vdd=port(1, 'supply'), io=port(2, 'input', vih=1.2, vil=0.5, abs_max=2.0), gnd=port(3, 'ground')), evidence=ev('SENSOR-1V8')),
    U5=ic(dict(vbus=port(1, 'supply', abs_max=14), gnd=port(2, 'ground')), evidence=ev('CHARGER-1')),
    U6=ic(dict(clk=port(1, 'push_pull', **OUT), tx=port(2, 'push_pull', **OUT), sda=port(3, 'tristate', **{**IO, **OUT}),
               scl=port(4, 'tristate', **{**IO, **OUT})), evidence=ev('MCU-1')),
    U7=ic(dict(clk=port(1, 'input', **IO), rx=port(2, 'input', **IO), sda=port(3, 'open_drain', vol=(0.4, 3e-3), **IO),
               scl=port(4, 'input', **IO)), evidence=ev('CODEC-1')),
    Y1=crystal(1, 2, c_load=9e-12, evidence=ev('XTAL-1')), TP1=connector((1,)))
MPN = dict(K1='RELAY-1', **{ref: device.evidence.mpn for ref, device in DEVICES.items() if device.evidence})


def passive(kind, value):
    return Part(value, 'Interop:Quad', (1, 2), kind=kind, untyped=(1, 2))


def declare(board):
    n, e = board.nets, board.expect
    for ref, device in DEVICES.items():
        board.device(ref, device)
    e.supply_or(sources=(n['VBUS'], n['VBAT']), devices=('D1', 'D2'), output=n['VSYS'])
    e.ideal_diode(device='Q1', input=n['VIN'], output=n['VPROT'], control=n['ID_GATE'])
    e.level_shifter(device='Q2', low=n['SIG_L'], high=n['SIG_H'], low_rail=n['3V3'], high_rail=n['5V'])
    e.flyback(device='D3', load=('K1.1', 'K1.2'), supply=n['12V'], switched=n['COIL'])
    e.clamp_rating(device='D4', line=n['VBUS'], v_max=5.5, protects=('U5.vbus',))
    e.rc_time(node=n['RESET_N'], charge=n['3V3'], return_net=n['GND'], min_s=5e-3, max_s=20e-3, reason='reset held past the supply ramp')
    e.feedback_voltage(device='U1', output=n['3V3'], return_net=n['GND'], volts=3.3)
    e.decoupled(device='U1', min_farads=4.7e-6)
    e.termination(driver='U6.clk', receiver='U7.clk', through=('R12',), min_ohm=22, max_ohm=47)
    e.crystal_load(device='Y1', return_net=n['GND'], stray=3e-12)
    e.levels(net=n['UART_TX'], v_max=3.45)
    e.levels(net=n['SDA'], v_max=3.45, ports=('U6.sda', 'U7.sda'), id='circuit:levels:sda-pair')
    e.i2c_bus(sda=n['SDA'], scl=n['SCL'], rail=n['3V3'], volts=3.45)
    e.test_access(net=n['RESET_N'])
    return board


def build():
    board = Board('circuit_families_fixture', outline=Outline(((0, 0), (90, 0), (90, 50), (0, 50))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in (
        'GND', '3V3', '5V', '12V', 'VBUS', 'VBAT', 'VSYS', 'VIN', 'VPROT', 'ID_GATE', 'SIG_L', 'SIG_H', 'COIL', 'RELAY', 'RESET_N', 'FB',
        'CLK_DRV', 'CLK', 'XIN', 'XOUT', 'UART_TX', 'SDA', 'SCL', '1V8', 'SENSE')}
    spots = iter(At(6 + 9 * (i % 9), 6 + 9 * (i // 9)) for i in range(45))

    def raw(ref, value, *nets):
        pins = {str(i): Pin(str(i)) for i in range(1, len(nets) + 1)}
        board.part(ref, value, 'Interop:Quad', pins, next(spots), 'fixture').pins(**{str(i): n[net] for i, net in enumerate(nets, 1)})

    def two(kind, ref, value, a, b):
        board.add(passive(kind, value), ref, next(spots), 'fixture').pins(**{'1': n[a], '2': n[b]})

    raw('D1', 'schottky', 'VBUS', 'VSYS')                       # two sources OR-ed onto VSYS
    raw('D2', 'schottky', 'VBAT', 'VSYS')
    raw('Q1', 'PFET', 'ID_GATE', 'VPROT', 'VIN')                # ideal diode: body diode from VIN to VPROT
    two('resistor', 'R1', '100k', 'ID_GATE', 'GND')
    raw('Q2', 'NFET', '3V3', 'SIG_L', 'SIG_H')                  # level shifter: gate on the low rail
    two('resistor', 'R2', '10k', 'SIG_L', '3V3')
    two('resistor', 'R3', '10k', 'SIG_H', '5V')
    raw('K1', 'relay coil', '12V', 'COIL')                      # no device model: named by its pads
    raw('D3', 'diode', 'COIL', '12V')                           # flyback: cathode on the supply
    raw('Q3', 'NFET', 'RELAY', 'GND', 'COIL')
    raw('D4', 'TVS', 'VBUS', 'GND')                             # cathode on the line
    raw('U5', 'charger', 'VBUS', 'GND')
    two('resistor', 'R10', '100k', '3V3', 'RESET_N')            # 10 ms
    two('capacitor', 'C10', '100nF', 'RESET_N', 'GND')
    raw('TP1', 'test point', 'RESET_N')
    raw('U1', 'buck', 'VSYS', 'GND', '3V3', 'FB')               # 0.6 V * (1 + 450k / 100k) = 3.3 V
    two('resistor', 'R11', '450k', '3V3', 'FB')
    two('resistor', 'R13', '100k', 'FB', 'GND')
    two('capacitor', 'C11', '10uF', 'VSYS', 'GND')
    two('capacitor', 'C12', '22uF', '3V3', 'GND')
    raw('U6', 'processor', 'CLK_DRV', 'UART_TX', 'SDA', 'SCL')
    raw('U7', 'codec', 'CLK', 'UART_TX', 'SDA', 'SCL')
    two('resistor', 'R12', '33R', 'CLK_DRV', 'CLK')             # series termination at the driver
    raw('Y1', '12MHz', 'XIN', 'XOUT')                           # 9 pF load: 12 pF and 12 pF in series plus 3 pF stray
    two('capacitor', 'C13', '12pF', 'XIN', 'GND')
    two('capacitor', 'C14', '12pF', 'XOUT', 'GND')
    two('resistor', 'R14', '4k7', 'SDA', '3V3')                 # I2C pull-ups
    two('resistor', 'R15', '4k7', 'SCL', '3V3')
    raw('U4', '1.8 V sensor', '1V8', 'SENSE', 'GND')            # tolerates 2 V: on neither bus
    board.rail(n['12V'], n['VBUS'], n['VBAT'], n['VIN'], n['1V8'])
    for ref, mpn in MPN.items():
        board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    return declare(board)
