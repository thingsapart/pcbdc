"""The examples of docs/circuit/*.md. Each region between a line `# [name]` and a line `# [/name]` is shown in the
docs verbatim (dedented) and runs here; tests/test_circuit_docs.py asserts both, and that the outputs the docs show
are what these examples print.

build(mistake=False) is the quick-start board: one n-channel FET that pulls a load-switch enable low, with its
pull-up. main() is the guide's board: a processor, that FET with its gate bias, a load switch, an indicator
component, a radio module that makes its own 3.3 V on a pad the board leaves without a net, an encoder, and a
cable connector to sensor(). system() joins the two boards. Names and figures are generic placeholders.
"""
# [qs-part]
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, nmos
from pcbdc.functions import Part
from pcbdc.board import At
from pcbdc.physical import Fabrication, Outline, Stackup

EV_NFET = Evidence('Maker', 'NFET-1', 'SOT-23', source='NFET-1 datasheet rev B: p.1 pinning, p.2 characteristics',
                   reviewed='A. Reviewer 2026-11-23', checked=('pads', 'electrical'))
NFET = Part('NFET-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3),
            device=nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), vgs_on=2.5, rds_on=3.0, coss=25e-12, evidence=EV_NFET))


def R(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))
# [/qs-part]


# [qs-board]
def build(mistake=False):
    board = Board('circuit_docs_fixture', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('3V3', 'GND', 'EN_N', 'LOAD_EN')}
    board.rail(n['3V3'])
    gate, source, drain = ('1', '3', '2') if mistake else ('1', '2', '3')     # mistake: drain and source exchanged
    board.add(NFET, 'Q1', At(10, 10), 'main').pins(**{gate: n['EN_N'], source: n['GND'], drain: n['LOAD_EN']})
    board.add(R('10k'), 'R1', At(20, 10), 'main').pins(**{'1': n['3V3'], '2': n['LOAD_EN']})
    board.sourcing('Q1', manufacturer='Maker', mpn='NFET-1')

    board.expect.open_drain_pulldown(device='Q1', control=n['EN_N'], output=n['LOAD_EN'], return_net=n['GND'],
                                     active_when='high', reason='EN_N high holds the load switch off')
    return board
# [/qs-board]


# [qs-show]
def show(board):
    for row in board.circuit_report():
        print(f"{row['status']:10} {row['id']}  {row['reason']}")
# [/qs-show]


# [guide-overlay]
from pcbdc import circuit


def overlay(board):
    """Declarations added to a board that was compiled and routed before they existed."""
    board.expect.pull('Q1.d', to=board.nets['3V3'], min_ohm=4.7e3, max_ohm=47e3, reason='load off by default')
    return board


def adopted(design):
    """The rows of the declarations of today's source, evaluated on the pads of the routed design."""
    return circuit.findings(overlay(build()), design=design)
# [/guide-overlay]


from pcbdc.board import Pin                                       # noqa: E402


def _board(name, width, height):
    board = Board(name, outline=Outline(((0, 0), (width, 0), (width, height), (0, height))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    return board


# [guide-evidence]
from pcbdc.circuit import connector, diode, encoder, ic, port

REVIEW = 'A. Reviewer 2026-11-23'
EV_MCU = Evidence('Maker', 'MCU-10', 'QFN-10', source='MCU-10 datasheet rev 3: table 2 pinout, table 9 DC levels',
                  reviewed=REVIEW, checked=('pads', 'electrical'), lcsc=('C9001',))
EV_SWITCH = Evidence('Maker', 'LSW-1', 'SOT-23-5', source='LSW-1 datasheet: p.2 pinout, p.4 EN thresholds, p.9 outline',
                     reviewed=REVIEW, checked=('pads', 'electrical', 'mechanical'))
# The fitted RADIO-B borrows the pad map of its sibling RADIO-A; two of its pads are not compared yet.
EV_RADIO = Evidence('Maker', 'RADIO-A', 'LGA-6', source='RADIO-A datasheet rev 2: p.5 pinout, p.9 DC levels',
                    reviewed=REVIEW, checked=('pads', 'electrical', 'mechanical')).also(
    'RADIO-B', source='RADIO-A data; RADIO-B datasheet not obtained', reviewed=REVIEW, checked=('pads',),
    open={'pads': ('5', '6')}, lcsc=('C9002',))

LEVELS = dict(supply='vdd', vih=2.0, vil=0.8, leak_ua=1)
DRIVE = dict(voh=(2.9, 0.004), vol=(0.4, 0.004))
MCU = Part('MCU-10', 'Interop:Quad', range(1, 11), untyped=range(1, 11), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), en_n=port(3, 'tristate', **LEVELS, **DRIVE, i_short=0.05),
    rx=port(4, 'input', **LEVELS), tx=port(5, 'push_pull', **LEVELS, **DRIVE), sense=port(6, 'analog'),
    led=port(7, 'push_pull', **LEVELS, **DRIVE), rx2=port(8, 'input', **LEVELS),
    enc_a=port(9, 'input', **LEVELS, pull=('up', 50e3)), enc_b=port(10, 'input', **LEVELS, pull=('up', 50e3))),
    evidence=EV_MCU))
LOAD_SWITCH = Part('LSW-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(dict(
    vin=port(1, 'supply'), gnd=port(2, 'ground'), en=port(3, 'input', supply='vin', vih=1.2, vil=0.4, leak_ua=1, c_in=5e-12),
    vout=port(4, 'supply')), evidence=EV_SWITCH, height_mm=(1.0, 1.1)))
RADIO = Part('RADIO-B', 'Interop:Quad', range(1, 7), untyped=range(1, 7), device=ic(dict(
    vin=port(1, 'supply'), gnd=port(2, 'ground'), vout=port(3, 'supply'),
    tx=port(4, 'push_pull', supply='vout', voh=(2.8, 0.002), vol=(0.3, 0.002)),
    irq=port(5, 'open_drain', vol=(0.4, 0.003)), rst=port(6, 'input', supply='vout', vih=2.3, vil=1.0)),
    evidence=EV_RADIO))
# [/guide-evidence]

# [guide-component]
from pcbdc.components import component

EV_LED = Evidence('Maker', 'LED-R', '0603', source='LED-R datasheet: p.1 polarity mark, p.2 VF', reviewed=REVIEW,
                  checked=('pads', 'electrical'))
LED = Part('LED-R', 'Interop:Quad', (1, 2), untyped=(1, 2), device=diode(a=2, k=1, style='led', vf=(1.8, 2.2), evidence=EV_LED))


@component('indicator', terminals=dict(drive='driving pin', gnd='ground'))
def indicator(c):
    """An LED behind its series resistor, lit while the drive pin is high."""
    n = c.nets
    c.add('R', R('680R')).pins(**{'1': n.drive, '2': n.MID})
    c.add('D', LED).pins(**{'2': n.MID, '1': n.gnd})
    c.expect.diode_orientation(device='D', anode='MID', cathode='gnd')
    c.expect.series_element(a='R.1', b='D.a', through=('R',), min_ohm=330, max_ohm=1e3)
# [/guide-component]


def main(declared=True):
    board = _board('circuit_docs_main', 90, 40)
    n = {name: board.net(name) for name in ('3V3', '5V', 'GND', 'EN_N', 'LOAD_EN', 'VLOAD', 'TX', 'RX', 'IRQ', 'RST',
                                             'SENSE', 'LED_DRV', 'CAB_TX', 'CAB_RX', 'ENC_A', 'ENC_B')}
    board.rail(n['3V3'], n['5V'])
    spots = iter(At(6 + 8 * (i % 10), 6 + 8 * (i // 10)) for i in range(40))

    def add(part, ref, nets):
        board.add(part, ref, next(spots), 'main').pins(**{str(i): net for i, net in enumerate(nets, 1) if net})

    def raw(ref, value, footprint, nets):
        pins = {str(i): Pin(str(i)) for i in range(1, len(nets) + 1)}
        board.part(ref, value, footprint, pins, next(spots), 'main').pins(**{str(i): net for i, net in enumerate(nets, 1) if net})

    add(MCU, 'U1', [n[k] for k in ('3V3', 'GND', 'EN_N', 'RX', 'TX', 'SENSE', 'LED_DRV', 'CAB_RX', 'ENC_A', 'ENC_B')])
    add(NFET, 'Q1', (n['EN_N'], n['GND'], n['LOAD_EN']))
    add(R('10k'), 'R1', (n['5V'], n['LOAD_EN']))
    add(R('100k'), 'R2', (n['EN_N'], n['3V3']))           # bias: Q1 on, load off, while U1 releases EN_N
    add(LOAD_SWITCH, 'U2', (n['5V'], n['GND'], n['LOAD_EN'], n['VLOAD']))
    add(RADIO, 'U3', (n['3V3'], n['GND'], None, n['RX'], n['IRQ'], n['RST']))   # vout (pad 3): the module's own 3.3 V
    add(R('4k7'), 'R4', (n['IRQ'], n['3V3']))
    add(R('100k'), 'R5', (n['VLOAD'], n['SENSE']))
    add(R('100k'), 'R6', (n['SENSE'], n['GND']))
    add(R('33R'), 'R7', (n['TX'], n['CAB_TX']))
    raw('J1', 'cable 4', 'Interop:Quad', (n['GND'], n['CAB_TX'], n['CAB_RX'], n['3V3']))
    raw('TP1', 'test pad', 'Interop:Pad', (n['RST'],))
    raw('ENC1', 'encoder', 'Interop:Bus3', (n['ENC_A'], n['ENC_B'], n['GND']))
    board.integrate(indicator(), 'LED', connect=dict(drive='LED_DRV', gnd='GND'), where=At(80, 30), module='main')
    for ref, mpn in (('U1', 'MCU-10'), ('Q1', 'NFET-1'), ('U2', 'LSW-1'), ('U3', 'RADIO-B'), ('D_LED', 'LED-R'),
                     ('J1', 'CBL-4'), ('ENC1', 'ENC-1')):
        board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    board.supplier('U3', lcsc='C9002', jlc_class='Extended')
    if declared:
        declare(board)
        modes(board)
        clearance(board)
    return board


# [guide-declare]
from pcbdc.board import Unknown

CABLE = connector(range(1, 5), evidence=Evidence('Maker', 'CBL-4', 'header', source='CBL-4 drawing', reviewed=REVIEW,
                                                 checked=('pads',)))
KNOB = encoder(1, 2, 3, evidence=Evidence('Maker', 'ENC-1', 'encoder', source='ENC-1 drawing: terminals A, B, C',
                                          reviewed=REVIEW, checked=('pads',)))


def declare(board):
    """What the circuit must do, written from the design notes, never read back from the wiring."""
    n, e = board.nets, board.expect
    board.device('J1', CABLE)                             # parts added with Design.part carry no model of their own
    board.device('TP1', connector((1,)))                  # a one-pad test point: no claim needed
    board.device('ENC1', KNOB)
    e.open_drain_pulldown(device='Q1', control=n['EN_N'], output=n['LOAD_EN'], return_net=n['GND'],
                          reason='load off unless the processor pulls EN_N low')
    e.pull('Q1.g', to=n['3V3'], max_ohm=220e3, reason='gate high, load off, while the processor is in reset')
    e.pull('U2.en', to=n['5V'], min_ohm=4.7e3, max_ohm=47e3)
    e.divider(top=n['VLOAD'], tap=n['SENSE'], bottom=n['GND'], ratio=0.5, tolerance=0.02)
    e.series_element(a='U1.tx', b='J1.2', through=('R7',), min_ohm=22, max_ohm=47)
    e.pin_on('U3.tx', n['RX'], reason='radio transmit pad on the processor RX line')
    e.pin_on('U3.irq', n['IRQ'], cls=Unknown, reason='pad 5 of RADIO-B is not compared with its own datasheet yet')
    e.test_access(n['RST'])
    board.circuit.encoder('knob', 'ENC1', a='U1.enc_a', b='U1.enc_b', common=n['GND'])
    return board
# [/guide-declare]


# [guide-modes]
def modes(board):
    n = board.nets
    reset = board.circuit.mode('reset', reason='processor in reset: EN_N released')
    reset.rail(n['3V3'], 3.3, tol=0.05).rail(n['5V'], 5.0, tol=0.05).rail(n['GND'], 0)
    reset.release('U1.en_n')
    reset.expect.on('Q1')
    reset.expect.level(n['LOAD_EN'], below='vil', of='U2.en', reason='load switch off in reset')
    reset.assume('firmware', 'EN_N stays released until the supervisor reports power good')

    run = board.circuit.mode('run', reason='processor drives EN_N low: load on')
    run.rail(n['3V3'], 3.3, tol=0.05).rail(n['5V'], 5.0, tol=0.05).rail(n['GND'], 0)
    run.drive('U1.en_n', 'low')
    run.expect.off('Q1')
    run.expect.level(n['LOAD_EN'], above='vih', of='U2.en')
    run.expect.rise(n['LOAD_EN'], within_s=20e-6, to='vih', of='U2.en', reason='load on within 20 us')

    radio = board.circuit.mode('radio', reason='radio powered, its regulator up')
    radio.rail(n['3V3'], 3.3, tol=0.05).rail(n['GND'], 0).rail('U3.vout', 3.3, tol=0.03)   # a pad without a net
    radio.drive('U3.tx', 'high')
    radio.expect.margin('U1.rx', high=0.4)
    return board
# [/guide-modes]


# [guide-clearance]
def clearance(board):
    board.circuit.clearance('lid', rect=(34, 0, 42, 10), side='F', max_height_mm=1.2, reason='parts under the lid rib')
# [/guide-clearance]


# [guide-whatif]
from pcbdc.circuit.options import Substitute

EV_NFET3 = Evidence('Other', 'NFET-3', 'SOT-23', source='NFET-3 datasheet rev A: p.1 pinning, p.3 characteristics',
                    reviewed=REVIEW, checked=('pads', 'electrical'), lcsc=('C9003',))
PARTS = {'NFET-3': Substitute(nmos(g=1, s=2, d=3, vgs_th=(1.5, 3.0), vgs_on=4.5, rds_on=2.0, coss=60e-12, evidence=EV_NFET3),
                              footprint='Interop:Bus3')}
# [/guide-whatif]


def sensor():
    board = _board('circuit_docs_sensor', 30, 20)
    n = {name: board.net(name) for name in ('GND', 'S_RX', 'S_TX', 'S_VDD', 'S_VDD_B')}
    pins = {str(i): Pin(str(i)) for i in range(1, 5)}
    board.part('J2', 'cable 4', 'Interop:Quad', pins, At(5, 5), 'sensor').pins(
        **{'1': n['GND'], '2': n['S_RX'], '3': n['S_TX'], '4': n['S_VDD']})
    board.part('U9', 'SENS-1', 'Interop:Quad', pins, At(15, 5), 'sensor').pins(
        **{'1': n['S_VDD'], '2': n['GND'], '3': n['S_RX'], '4': n['S_TX']})
    board.part('U8', 'SENS-1', 'Interop:Quad', pins, At(25, 5), 'sensor').pins(**{'1': n['S_VDD_B'], '2': n['GND']})
    ev = dict(reviewed=REVIEW, checked=('pads',))
    board.device('J2', CABLE)
    board.device(('U8', 'U9'), ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), rx=port(3, 'input'), tx=port(4, 'push_pull')),
                                  evidence=Evidence('Maker', 'SENS-1', 'DFN-4', source='SENS-1 datasheet p.3 pinout', **ev)))
    for ref, mpn in (('J2', 'CBL-4'), ('U8', 'SENS-1'), ('U9', 'SENS-1')):
        board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    board.circuit.rail('GND', 'ground')
    return board


# [guide-system]
from pcbdc.circuit.system import System, straight


def system():
    unit = System('unit')
    core = unit.board('main', main())
    probe = unit.board('probe', sensor())                         # U8: a second sensor, fitted, left unpowered
    unit.cable('cable', core['J1'], probe['J2'], straight(4))     # contact k meets contact k
    e = unit.expect
    e.connects('tx-to-sensor', core.pin('U1.tx'), probe.pin('U9.rx'), max_ohm=100, through=core['R7'])
    e.connects('sensor-to-rx', probe.pin('U9.tx'), core.pin('U1.rx2'))
    e.connects('sensor-supply', probe.pin('U9.vdd'), core.net('3V3'))
    e.not_fed('spare-unpowered', probe.pin('U8.vdd'), reason='second sensor stays off until its firmware exists')
    return unit
# [/guide-system]



from pcbdc.circuit import battery, charger, resistor, switching_supply, thermistor  # noqa: E402

EV_BUCK = Evidence('Maker', 'BUCK-1', 'SOT-563', source='BUCK-1 datasheet rev C: p.1 pinning, p.4 tables',
                   reviewed=REVIEW, checked=('pads', 'electrical'))
EV_CHG = Evidence('Maker', 'CHG-1', 'SOT-23-5', source='CHG-1 datasheet rev B: p.2 pinning, p.3 tables, eq. 1',
                  reviewed=REVIEW, checked=('pads', 'electrical'))
EV_PACK = Evidence('Maker', 'PACK-1', 'pouch cell', source='PACK-1 specification rev A: charging, table 2',
                   reviewed=REVIEW, checked=('electrical',))


def supplies():
    """A cell VBAT charged from VBUS by U6 (programming resistor R12, thermistor RT1 on TS) and a buck U5 from VBAT
    to 3V3 (divider R10 over R11 on FB, EN tied to VBAT)."""
    board = _board('circuit_docs_supplies', 40, 30)
    n = {name: board.net(name) for name in ('VBUS', 'VBAT', 'SW', '3V3', 'FB', 'PROG', 'TS', 'GND')}
    spots, five = iter(At(5 + 6 * i, 10) for i in range(6)), (1, 2, 3, 4, 5)
    for ref, mpn, nets in (('U5', 'BUCK-1', ('VBAT', 'GND', 'SW', 'FB', 'VBAT')),
                           ('U6', 'CHG-1', ('VBUS', 'VBAT', 'GND', 'PROG', 'TS'))):
        board.add(Part(mpn, 'Interop:Quad', five, untyped=five), ref, next(spots), 'power').pins(
            **{str(i): n[net] for i, net in zip(five, nets)})
        board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    for ref, value, a, b in (('R10', '45.3k', '3V3', 'FB'), ('R11', '10k', 'FB', 'GND'), ('R12', '2.4k', 'PROG', 'GND'),
                             ('RT1', '10k', 'TS', 'GND')):
        board.add(R(value), ref, next(spots), 'power').pins(**{'1': n[a], '2': n[b]})
        board.device(ref, resistor(tol=0.01))
    return declare_supplies(board)


# [guide-supplies]
def declare_supplies(board):
    n, e = board.nets, board.expect
    board.device('U5', switching_supply(
        topology='buck', vin=1, gnd=2, sw=3, fb=4, en=5, vref_v=0.6, vref_tol=0.015, input_min_v=2.7,
        input_max_v=5.5, current_max_a=1.0, headroom_v=0.4, frequency_hz=(1.2e6, 1.8e6), on_time_min_s=80e-9,
        enable_on_v=1.2, enable_off_v=0.4, uvlo_max_v=2.6, evidence=EV_BUCK))
    board.device('U6', charger(vin=1, bat=2, gnd=3, prog=4, ts=5, prog_k=1000.0, prog_tol=0.1, regulation_v=4.2,
                               regulation_tol=0.0075, evidence=EV_CHG))    # I = 1000 V / R within 10 %
    board.device('RT1', thermistor(r25=10e3, beta=3435, tol=0.01, source='NTC-1 datasheet p.2'))
    pack = battery(charge_voltage_max_v=4.25, charge_current_max_a=0.5, temperature_c=(0, 45), evidence=EV_PACK)
    e.switching_supply_range(device='U5', input=n['VBAT'], output=n['3V3'], return_net=n['GND'], input_min_v=3.0,
                             input_max_v=4.25, required_min_v=3.2, required_max_v=3.45, load_a=0.4)
    e.charge_limits(device='U6', supply=n['VBUS'], battery=n['VBAT'], return_net=n['GND'], pack=pack)
    return board
# [/guide-supplies]
