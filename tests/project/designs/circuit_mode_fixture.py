"""Operating-mode fixture (docs/circuit/internals.md, section 7). Two drivers on one line: a shift register drives
SR_Q, which reaches MISO through R1; the processor's MISO pin and a second receiver sit on MISO. An enable held
low out of reset: R3 biases the gate of Q1 high while the processor's grant pin is released, Q1 pulls SRC_EN (with
its pull-up R2) down at the load switch. Two instances of a component that states its own mode (an indicator)."""
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, diode, ic, nmos, port, resistor
from pcbdc.components import component
from pcbdc.functions import Part
from pcbdc.board import At
from pcbdc.physical import Fabrication, Outline, Stackup

REVIEWED = dict(source='datasheet: pinning and limits', reviewed='fixture 2026-11-23', checked=('pads', 'electrical'))
EV = {mpn: Evidence('Maker', mpn, 'fixture', **REVIEWED) for mpn in ('MCU-1', 'SR-1', 'RX-1', 'NFET-2', 'LED-1', 'RES-1')}
LEVELS = dict(supply='vdd', vih=2.0, vil=0.8, leak_ua=1)
DRIVE = dict(voh=(2.9, 0.004), vol=(0.4, 0.004), i_max=0.02, i_short=0.05)

MCU = Part('MCU-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), miso=port(3, 'tristate', **LEVELS, **DRIVE),
    grant=port(4, 'tristate', **LEVELS, **DRIVE)), evidence=EV['MCU-1']))
SR = Part('SR-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), q=port(3, 'push_pull', supply='vdd', **DRIVE)), evidence=EV['SR-1']))
RX = Part('RX-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), **{'in': port(3, 'input', supply='vdd', vih='0.7*vdd', vil='0.3*vdd', leak_ua=1)}),
    evidence=EV['RX-1']))
NFET = Part('NFET-2', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3),
            device=nmos(g=1, s=2, d=3, vgs_th=(0.8, 1.5), vgs_on=2.5, rds_on=3.0, body_vf=(0.5, 1.2), evidence=EV['NFET-2']))
LED = Part('LED-1', 'Interop:Quad', (1, 2), untyped=(1, 2), device=diode(a=1, k=2, style='led', vf=(1.8, 2.2), evidence=EV['LED-1']))


def R(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))


@component('indicator', terminals=dict(vcc='supply', gnd='ground'))
def indicator(c):
    """An LED behind its series resistor, lit whenever the supply is up."""
    n = c.nets
    c.add('R', R('680R')).pins(**{'1': n.vcc, '2': n.MID})
    c.add('D', LED).pins(**{'1': n.MID, '2': n.gnd})
    lit = c.circuit.mode('lit', reason='supply up').rail('vcc', 3.3, tol=0.05).rail('gnd', 0)
    lit.expect.current('D', min_ma=1, max_ma=5, reason='visible and within the LED rating')


def build():
    board = Board('circuit_mode_fixture', outline=Outline(((0, 0), (90, 0), (90, 40), (0, 40))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('3V3', 'GND', 'SR_Q', 'MISO', 'HOLD', 'SRC_EN')}
    spots = iter(At(6 + 9 * i, 8) for i in range(9))

    def add(part, ref, *nets):
        board.add(part, ref, next(spots), 'fixture').pins(**{str(i): net for i, net in enumerate(nets, 1)})

    add(MCU, 'U1', n['3V3'], n['GND'], n['MISO'], n['HOLD'])
    add(SR, 'U2', n['3V3'], n['GND'], n['SR_Q'])
    add(RX, 'U3', n['3V3'], n['GND'], n['MISO'])           # a second receiver on the line
    add(R('2k2'), 'R1', n['SR_Q'], n['MISO'])              # keeps the two drivers apart
    add(NFET, 'Q1', n['HOLD'], n['GND'], n['SRC_EN'])      # holds the source enable low until the processor grants
    add(R('10k'), 'R2', n['3V3'], n['SRC_EN'])
    add(R('100k'), 'R3', n['3V3'], n['HOLD'])              # bias: Q1 on while the grant pin is released
    add(RX, 'U4', n['3V3'], n['GND'], n['SRC_EN'])         # the load switch's enable input
    board.rail(n['3V3'])
    for i, name in enumerate(('PWR', 'RUN')):
        board.integrate(indicator(), name, connect=dict(vcc='3V3', gnd='GND'), where=At(6 + 9 * i, 30), module='fixture')
    board.device('R1', resistor(tol=0.01, evidence=EV['RES-1']))
    board.sourcing('R1', manufacturer='Maker', mpn='RES-1')
    for ref, c in board.components.items():
        if c.value in EV:
            board.sourcing(ref, manufacturer='Maker', mpn=c.value)
    board.expect.open_drain_pulldown(device='Q1', control=n['HOLD'], output=n['SRC_EN'], return_net=n['GND'], active_when='high')

    clash = board.circuit.mode('clash', reason='the processor drives MISO low while the shift register drives high')
    clash.rail(n['3V3'], 3.3, tol=0.05).rail(n['GND'], 0).drive('U2.q', 'high').drive('U1.miso', 'low')
    clash.expect.margin('U3.in', low=0.2, high=0.4)
    clash.expect.contention(n['MISO'], max_ma=4)

    read = board.circuit.mode('read', reason='the processor listens')
    read.rail(n['3V3'], 3.3, tol=0.05).rail(n['GND'], 0).drive('U2.q', 'high').release('U1.miso')
    read.expect.margin('U1.miso', high=0.4)

    reset = board.circuit.mode('reset', reason='processor in reset, pins released')
    reset.expect.level(n['SRC_EN'], below='vil', of='U4.in')            # conditions may follow the expectations
    reset.expect.on('Q1')
    reset.rail(n['3V3'], 3.3, tol=0.05).rail(n['GND'], 0).release('U1.grant')
    reset.assume('firmware', 'the grant pin is not driven before the controller reports attach')
    return board
