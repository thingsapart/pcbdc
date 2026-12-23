"""Circuit intent fixture (docs/circuit/internals.md): a pull-down FET with its pull-up, a back-to-back pair with gate
driver and bias, a reverse-polarity FET, a divider, an LED behind a series resistor, a clamp, a sensor whose
model is borrowed from a sibling part, two instances of a component that states its own contracts, and parts
nobody modelled (processor, load switch, connectors). build(declared=False) is the same board without any circuit
declaration, as a board routed before it adopted them; declare(board) is the overlay that adds them."""
from pathlib import Path

from pcbdc.board import Board, Unknown
from pcbdc.circuit import Evidence, diode, ic, nmos, pmos, port, resistor
from pcbdc.components import component
from pcbdc.functions import Part
from pcbdc.board import At, Pin
from pcbdc.physical import Fabrication, Outline, Stackup

REVIEWED = dict(source='datasheet: pinning and limits', reviewed='fixture 2026-11-23', checked=('pads', 'electrical'))
EV_NFET = Evidence('Maker', 'NFET-1', 'SOT-23', lcsc=('C1001',), **REVIEWED)
EV_PFET = Evidence('Maker', 'PFET-1', 'SOT-23', lcsc=('C1002',), **REVIEWED)
EV_LED = Evidence('Maker', 'LED-1', '0603', **REVIEWED)
EV_ESD = Evidence('Maker', 'ESD-2', 'SOT-143', **REVIEWED)
EV_IMU = Evidence('Maker', 'IMU-16X', 'LGA-4', source='datasheet rev 4', reviewed='fixture 2026-11-22',
                  checked=('pads', 'electrical', 'mechanical'), lcsc=('C111',)).also(
    'IMU-V', source='register drivers; own datasheet not obtained', reviewed='fixture 2026-11-23', checked=('pads',),
    open={'pads': (2, 3)}, lcsc=('C17496470',))

NFET = Part('NFET-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3),
            device=nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.5), vgs_on=4.5, rds_on=5.0, evidence=EV_NFET))
PFET = Part('PFET-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3),
            device=pmos(g=1, s=2, d=3, vgs_th=(0.7, 1.4), vgs_on=4.5, rds_on=0.1, evidence=EV_PFET))
IMU = Part('IMU', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4),
           device=ic(dict(vdd=port(1, 'supply'), sdo=port(2, 'push_pull'), cs=port(3, 'input'), scl=port(4, 'input')), evidence=EV_IMU))
ESD = ic(dict(io1=port(1, 'analog'), io2=port(2, 'analog'), gnd=port(3, 'ground'), vbus=port(4, 'supply')), evidence=EV_ESD)
FITTED = dict(NFET=('NFET-1', 'C1001'), PFET=('PFET-1', 'C1002'))


def R(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))


@component('switched divider', terminals=dict(bat='cell', gnd='ground', enable='run rail', sense='ADC input'))
def switched_divider(c, *, declared=True):
    """A divider on the cell that draws current only while the run rail is up."""
    n = c.nets
    c.add('Q', PFET).pins(**{'1': n.GATE, '2': n.bat, '3': n.SW})
    c.add('Q_DRV', NFET).pins(**{'1': n.enable, '2': n.gnd, '3': n.GATE})
    c.add('R_G', R('1M')).pins(**{'1': n.bat, '2': n.GATE})
    c.add('R_TOP', R('100k')).pins(**{'1': n.SW, '2': n.sense})
    c.add('R_BOT', R('100k')).pins(**{'1': n.sense, '2': n.gnd})
    if declared:
        c.expect.high_side_switch(device='Q', control='GATE', supply='bat', output='SW', active_when='low')
        c.expect.open_drain_pulldown(device='Q_DRV', control='enable', output='GATE', return_net='gnd', active_when='high')
        c.expect.pull('Q.g', to='bat', max_ohm=2e6, reason='gate follows the cell: off by default')
        c.expect.divider(top='SW', tap='sense', bottom='gnd', ratio=0.5)


def declare(board):
    """The board's circuit declarations: device models of the raw parts, then what the circuit must do."""
    n, e = board.nets, board.expect
    board.device('D1', diode(a=1, k=2, style='led', vf=(1.8, 2.2), evidence=EV_LED))
    board.device('U3', ESD)
    board.device(lambda c: c.value == '330R', resistor())
    e.open_drain_pulldown(device='Q1', control=n['ID_N'], output=n['SRC_EN'], return_net=n['GND'], active_when='high')
    e.pull('U2.3', to=n['3V3'], min_ohm=4.7e3, max_ohm=47e3, reason='source enabled until Q1 pulls the enable down')
    e.pull('Q1.g', to=n['GND'], max_ohm=1e6, reason='pull-down off while the processor is in reset')
    e.bidirectional_isolation(devices=('Q2', 'Q3'), a=n['VBUS_A'], b=n['VBUS_B'], control=n['CAP_GATE'], common='source',
                              avoid=('R9',))
    e.low_side_switch(device='Q5', control=n['CAP_EN'], load=n['CAP_GATE'], return_net=n['GND'])
    e.pull('Q2.g', to=n['CAP_MID'], max_ohm=1e6, reason='pair off until the driver pulls the gates down')
    e.reverse_polarity(device='Q4', input=n['VIN'], output=n['VSYS'], return_net=n['GND'])
    e.divider(top=n['VSYS'], tap=n['VSYS_SENSE'], bottom=n['GND'], ratio=0.5, tolerance=0.02)
    e.diode_orientation(device='D1', anode=n['LED_A'], cathode=n['GND'], reason='indicator lights when the processor drives high')
    e.series_element(a='U1.4', b='D1.a', through=('R7',), min_ohm=220, max_ohm=470)
    e.clamp(device='U3', lines=(n['DP'], n['DM']), return_net=n['GND'], rail=None)
    e.path(n['VIN'], n['VSYS'], through=('Q4',), reason='supply reaches the system through the protection FET')
    e.no_path(n['VSYS'], n['VIN'], off=('Q4',), through=('Q4',), id='circuit:no-path:backfeed')
    e.pin_on('U5.scl', n['IMU_SCL'])
    e.pin_on('U5.sdo', n['IMU_SDO'], cls=Unknown, reason='pad map of pads 2, 3 is still open for the fitted part')
    e.not_fitted('R9', variants=('base',), reason='the link across the pair is open in the shipped assembly')
    e.part_evidence('U5', claims=('pads',))
    e.part_evidence('Q1', claims=('pads', 'electrical'))
    return board


def build(declared=True):
    board = Board('circuit_switch_fixture', outline=Outline(((0, 0), (90, 0), (90, 50), (0, 50))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    board.assemblies = ['base', 'service']
    n = {name: board.net(name) for name in (
        '3V3', 'GND', 'VIN', 'VSYS', 'VBUS_A', 'VBUS_B', 'CAP_MID', 'CAP_GATE', 'CAP_EN', 'ID_N', 'SRC_EN', 'RP_GATE',
        'VSYS_SENSE', 'LED_DRV', 'LED_A', 'DP', 'DM', 'IMU_SDO', 'IMU_CS', 'IMU_SCL', 'BAT_SENSE', 'AUX_SENSE')}
    spots = iter(At(6 + 9 * (i % 9), 6 + 9 * (i // 9)) for i in range(45))

    def add(part, ref, *nets, population=None):
        board.add(part, ref, next(spots), 'fixture', population=population).pins(**{str(i): net for i, net in enumerate(nets, 1)})

    def raw(ref, value, *nets):
        pins = {str(i): Pin(str(i)) for i in range(1, len(nets) + 1)}
        board.part(ref, value, 'Interop:Quad', pins, next(spots), 'fixture').pins(**{str(i): net for i, net in enumerate(nets, 1)})

    add(NFET, 'Q1', n['ID_N'], n['GND'], n['SRC_EN'])                  # pulls the source enable down while ID_N is high
    add(R('10k'), 'R1', n['3V3'], n['SRC_EN'])
    add(R('100k'), 'R2', n['ID_N'], n['GND'])
    add(PFET, 'Q2', n['CAP_GATE'], n['CAP_MID'], n['VBUS_A'])          # back to back, common sources
    add(PFET, 'Q3', n['CAP_GATE'], n['CAP_MID'], n['VBUS_B'])
    add(NFET, 'Q5', n['CAP_EN'], n['GND'], n['CAP_GATE'])              # gate driver
    add(R('100k'), 'R3', n['CAP_GATE'], n['CAP_MID'])                  # bias: gates at the sources, pair off
    add(R('0R'), 'R9', n['VBUS_A'], n['VBUS_B'], population='service') # a link the service assembly fits across the pair
    add(PFET, 'Q4', n['RP_GATE'], n['VSYS'], n['VIN'])                 # reverse polarity: drain on the input
    add(R('100k'), 'R4', n['RP_GATE'], n['GND'])
    add(R('100k'), 'R5', n['VSYS'], n['VSYS_SENSE'])
    add(R('100k'), 'R6', n['VSYS_SENSE'], n['GND'])
    raw('R7', '330R', n['LED_DRV'], n['LED_A'])
    raw('D1', 'LED', n['LED_A'], n['GND'])
    raw('U3', 'ESD array', n['DP'], n['DM'], n['GND'], None)
    add(IMU, 'U5', n['3V3'], n['IMU_SDO'], n['IMU_CS'], n['IMU_SCL'])
    raw('U1', 'processor', n['3V3'], n['GND'], n['ID_N'], n['LED_DRV'])          # no device model: these four stay unmodelled
    raw('U2', 'load switch', n['VSYS'], n['GND'], n['SRC_EN'], n['VBUS_A'])
    raw('J1', 'USB-C', n['VBUS_B'], n['DP'], n['DM'], n['GND'])
    raw('J2', 'supply input', n['VIN'], n['GND'])
    board.rail(n['3V3'], n['VIN'])
    switches = [board.integrate(switched_divider(declared=declared), name, connect=dict(bat=bat, gnd='GND', enable='3V3', sense=sense),
                                where=At(6 + 9 * i, 42), module='fixture')
                for i, (name, bat, sense) in enumerate((('BAT', 'VSYS', 'BAT_SENSE'), ('AUX', 'VIN', 'AUX_SENSE')))]
    fets = {ref: 'NFET' if c.value == 'NFET-1' else 'PFET' for ref, c in board.components.items() if c.value in ('NFET-1', 'PFET-1')}
    for ref, kind in fets.items():
        board.sourcing(ref, manufacturer='Maker', mpn=FITTED[kind][0])
        board.supplier(ref, lcsc=FITTED[kind][1], jlc_class='Basic')
    for ref, mpn in (('D1', 'LED-1'), ('U3', 'ESD-2'), ('U5', 'IMU-V')):
        board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    board.supplier('U5', lcsc='C17496470', jlc_class='Extended')
    return declare(board) if declared else board
