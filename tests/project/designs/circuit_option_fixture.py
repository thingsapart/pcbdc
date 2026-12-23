"""Build-option fixture (docs/circuit/internals.md, section 10): a charger's temperature-sense divider set by hand.

REGN -> R_TOP 5.1k -> TS; R_TOP2 27k + solder jumper SJ_A in parallel with R_TOP; TS -> R_BOT 27k -> GND; R_BOT2
56k + SJ_B and R_FIX 10k + SJ_FIX from TS to GND; the two-pad land J_NTC from TS to GND for a thermistor soldered
by hand. The charger U1 compares TS with thresholds that are shares of REGN: above cold or below hot it stops
charging, below warm it charges with less current. Options: as delivered (TS 84 % of REGN: reads cold, charging
blocked), no-thermistor (SJ_FIX: 58.9 %, always normal), ntc-b3435 (a 10k B3435 NTC on J_NTC), ntc-b3950 (SJ_A and
SJ_B with a 10k B3950 NTC); forbidden: the B3950 bridges with the B3435 part, SJ_FIX with an NTC. build(lite=True)
adds the assembly variant lite, which leaves R_BOT2 off. Parts, thresholds and figures are generic placeholders.
"""
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, ic, jumper, land, port, reading, resistor, thermistor
from pcbdc.circuit.options import Substitute
from pcbdc.functions import Part
from pcbdc.board import At
from pcbdc.physical import Fabrication, Outline, Stackup

REVIEWED = dict(reviewed='fixture 2026-11-24', checked=('pads', 'electrical'))
EV_CHG = Evidence('Maker', 'CHG-1', 'QFN', source='CHG-1 datasheet: pinout, TS thresholds (share of REGN)', **REVIEWED)
EV_RES = Evidence('Maker', 'RES-1', '0402', source='RES-1 datasheet: 1 % tolerance', **REVIEWED)
EV_B3435 = Evidence('Maker', 'NTC-3435', 'leaded', source='NTC-3435 datasheet: R25 10k 1 %, B25/85 3435 K 1 %', **REVIEWED)
EV_B3950 = Evidence('Maker', 'NTC-3950', 'leaded', source='NTC-3950 datasheet: R25 10k 1 %, B25/50 3950 K 1 %', **REVIEWED)
THRESHOLDS = dict(cold=(0.730, 0.735, 0.740), warm=(0.4425, 0.4475, 0.4525), hot=(0.339, 0.34375, 0.3485))
CHARGER = Part('CHG-1', 'Interop:Quad', (1, 2, 3), untyped=(1, 2, 3), device=ic(dict(
    regn=port(1, 'supply'), gnd=port(2, 'ground'), ts=port(3, 'analog', supply='regn', leak_ua=0.1, thresholds=THRESHOLDS)), evidence=EV_CHG))
NTC_B3435 = Substitute(thermistor(r25=10e3, beta=3435, beta_tol=0.01, tol=0.01, source='B25/85', evidence=EV_B3435), value='10k B3435')
NTC_B3950 = Substitute(thermistor(r25=10e3, beta=3950, beta_tol=0.01, tol=0.01, source='B25/50', evidence=EV_B3950), value='10k B3950')
NTC = ('ntc-b3435', 'ntc-b3950', 'b3950-bridges-b3435-part', 'fixed-with-ntc')


def two_pad(value):
    return Part(value, 'Interop:Quad', (1, 2), untyped=(1, 2))


def build(lite=False):
    board = Board('circuit_option_fixture', outline=Outline(((0, 0), (60, 0), (60, 30), (0, 30))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('REGN', 'GND', 'TS', 'TOP_B', 'BOT_B', 'FIX_B')}
    spots = iter(At(5 + 6 * i, 10) for i in range(12))

    def add(part, ref, a, b, population=None):
        board.add(part, ref, next(spots), 'ts', population=population).pins(**{'1': a, '2': b})
    board.add(CHARGER, 'U1', next(spots), 'ts').pins(**{'1': n['REGN'], '2': n['GND'], '3': n['TS']})
    if lite:
        board.assemblies = ['full', 'lite']
    for ref, value, a, b in (('R_TOP', '5.1k', 'REGN', 'TS'), ('R_TOP2', '27k', 'REGN', 'TOP_B'), ('R_BOT', '27k', 'TS', 'GND'),
                             ('R_BOT2', '56k', 'TS', 'BOT_B'), ('R_FIX', '10k', 'TS', 'FIX_B')):
        add(two_pad(value), ref, n[a], n[b], population='full' if lite and ref == 'R_BOT2' else None)
        board.device(ref, resistor(tol=0.01, evidence=EV_RES))
        board.sourcing(ref, manufacturer='Maker', mpn='RES-1')
    for ref, a, b in (('SJ_A', 'TOP_B', 'TS'), ('SJ_B', 'BOT_B', 'GND'), ('SJ_FIX', 'FIX_B', 'GND')):
        add(two_pad('SJ'), ref, n[a], n[b])
        board.device(ref, jumper(default='open'))
    add(two_pad('NTC'), 'J_NTC', n['TS'], n['GND'])
    board.device('J_NTC', land(1, 2))
    board.sourcing('U1', manufacturer='Maker', mpn='CHG-1')
    options(board)
    return board


# [options-declare]
def options(board):
    n, option = board.nets, board.circuit.option
    option('as-delivered', reason='no bridge closed, nothing on J_NTC: TS reads cold until the board is configured')
    option('no-thermistor', closed='SJ_FIX', reason='fixed 10k from TS: the charger always sees a normal temperature')
    option('ntc-b3435', attach={'J_NTC': NTC_B3435}, reason='10k B3435 NTC soldered to J_NTC')
    option('ntc-b3950', closed=('SJ_A', 'SJ_B'), attach={'J_NTC': NTC_B3950}, reason='10k B3950 NTC with its divider')
    option('b3950-bridges-b3435-part', closed=('SJ_A', 'SJ_B'), attach={'J_NTC': NTC_B3435}, forbidden='hot cutoff moves to 65 °C')
    option('fixed-with-ntc', closed='SJ_FIX', attach={'J_NTC': NTC_B3435}, forbidden='the thermistor no longer sets the window')
    board.circuit.exclusive('SJ_FIX', 'J_NTC', reason='the fixed resistor replaces the thermistor')

    ts = reading(n['TS'], of='U1.ts', cold=('cold', None), normal=('warm', 'cold'), warm=('hot', 'warm'), hot=(None, 'hot'))
    charge = board.circuit.mode('charge', reason='charger on: TS against shares of REGN').rail(n['REGN'], 5.0).rail(n['GND'], 0)
    at = (-8, 5, 40, 50, 66)            # °C
    charge.expect.points('delivered', reads=ts, vary='temperature_c', at=dict.fromkeys(at, 'cold'), options='as-delivered')
    charge.expect.points('fixed', reads=ts, vary='temperature_c', at=dict.fromkeys(at, 'normal'), options='no-thermistor')
    charge.expect.points('ntc', reads=ts, vary='temperature_c', at=dict(zip(at, ('cold', 'normal', 'normal', 'warm', 'hot'))), options=NTC)
    charge.expect.crossings('ntc', reads=ts, vary='temperature_c', within=dict(cold=(-5, 5), warm=(40, 50), hot=(55, 63)), options=NTC)
    board.expect.divider(top=n['REGN'], tap=n['TS'], bottom=n['GND'], ratio=0.841, options='as-delivered')
    board.expect.divider(top=n['REGN'], tap=n['TS'], bottom=n['GND'], ratio=0.589, options='no-thermistor')
    return board
# [/options-declare]
