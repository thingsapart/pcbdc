"""Edge-time, substitution and module-supply fixture (docs/circuit/internals.md, sections 7 and 9). A single-FET level
shifter: Q1 (gate on 3V3) between the open-drain line SDA_LV (R1 10k to 3V3) and SDA_HV (R2 4k7 to 5V), read by U2
at 5 V over a cable stated as 100 pF. A high-side switch: Q2 (p-channel) from 5V to VOUT, its gate EN_N pulled up by
R3 10k and pulled low by the processor's open-drain U1.en. A module U3 that powers its output from its own 3.3 V
regulator, whose pad 1 is left without a net on the board, drives LED_DRV into R5."""
from pathlib import Path

from pcbdc.board import Board
from pcbdc.circuit import Evidence, ic, nmos, pmos, port
from pcbdc.functions import Part
from pcbdc.board import At
from pcbdc.physical import Fabrication, Outline, Stackup

REVIEWED = dict(source='datasheet: pinning, limits, capacitances', reviewed='fixture 2026-11-23', checked=('pads', 'electrical'))
EV = {mpn: Evidence('Maker', mpn, 'fixture', lcsc=(f'C{100 + i}',), **REVIEWED)
      for i, mpn in enumerate(('MCU-2', 'RX-5', 'NFET-3', 'PFET-1', 'PFET-9', 'MOD-1'))}
OPEN_DRAIN = dict(vol=(0.4, 0.004), leak_ua=0, c_in=5e-12)

MCU = Part('MCU-2', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), sda=port(3, 'open_drain', **OPEN_DRAIN), en=port(4, 'open_drain', **OPEN_DRAIN)),
    evidence=EV['MCU-2']))
RX = Part('RX-5', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), **{'in': port(3, 'input', supply='vdd', vih='0.7*vdd', vil='0.3*vdd', leak_ua=0, c_in=10e-12)}),
    evidence=EV['RX-5']))
NFET = Part('NFET-3', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=nmos(
    g=1, s=2, d=3, vgs_th=(0.8, 1.5), vgs_on=2.5, rds_on=3.0, body_vf=(0.5, 1.2), ciss=50e-12, coss=10e-12, evidence=EV['NFET-3']))


def PFET(mpn='PFET-1', ciss=500e-12):
    return Part(mpn, 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=pmos(
        g=1, s=2, d=3, vgs_th=(0.6, 1.2), vgs_on=2.5, rds_on=0.1, body_vf=(0.5, 1.2), ciss=ciss, coss=100e-12, evidence=EV[mpn]))


MODULE = Part('MOD-1', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=ic(dict(
    vout=port(1, 'supply'), gnd=port(2, 'ground'), out=port(3, 'push_pull', supply='vout', voh=(2.9, 0.004), vol=(0.4, 0.004))),
    evidence=EV['MOD-1']))
# What a project's part table looks like to python -m pcbdc.circuit --parts circuit_timing_fixture:PARTS.
PARTS = {'PFET-1': PFET(), 'PFET-9': PFET('PFET-9', ciss=2e-9)}


def R(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))


def build():
    board = Board('circuit_timing_fixture', outline=Outline(((0, 0), (90, 0), (90, 40), (0, 40))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('3V3', '5V', 'GND', 'SDA_LV', 'SDA_HV', 'EN_N', 'VOUT', 'LED_DRV')}
    spots = iter(At(6 + 9 * i, 8 + 16 * (i // 9)) for i in range(18))

    def add(part, ref, *nets):
        board.add(part, ref, next(spots), 'fixture').pins(**{str(i): net for i, net in enumerate(nets, 1) if net is not None})

    add(MCU, 'U1', n['3V3'], n['GND'], n['SDA_LV'], n['EN_N'])
    add(R('10k'), 'R1', n['3V3'], n['SDA_LV'])
    add(NFET, 'Q1', n['3V3'], n['SDA_LV'], n['SDA_HV'])
    add(R('4k7'), 'R2', n['5V'], n['SDA_HV'])
    add(RX, 'U2', n['5V'], n['GND'], n['SDA_HV'])
    add(PFET(), 'Q2', n['EN_N'], n['5V'], n['VOUT'])
    add(R('10k'), 'R3', n['5V'], n['EN_N'])
    add(R('1k'), 'R4', n['VOUT'], n['GND'])
    add(MODULE, 'U3', None, n['GND'], n['LED_DRV'])         # pad 1: the module's own 3.3 V, left open
    add(R('10k'), 'R5', n['LED_DRV'], n['GND'])
    for ref, c in board.components.items():
        if c.value in EV:
            board.sourcing(ref, manufacturer='Maker', mpn=c.value)
    board.expect.level_shifter(device='Q1', low=n['SDA_LV'], high=n['SDA_HV'], low_rail=n['3V3'], high_rail=n['5V'])

    def mode(name, reason):
        return board.circuit.mode(name, reason=reason).rail(n['3V3'], 3.3).rail(n['5V'], 5.0).rail(n['GND'], 0)

    idle = mode('bus-idle', 'the processor releases SDA: the 5 V side rises through R2').release('U1.sda').release('U1.en')
    idle.capacitance(n['SDA_HV'], 100e-12)
    idle.expect.rise(n['SDA_HV'], within_s=1e-6, to='vih', of='U2.in', reason='a 400 kHz bit leaves 1 us for the edge')
    on = mode('load-on', 'the processor pulls EN_N low: Q2 on').drive('U1.en', 'low').release('U1.sda')
    off = mode('load-off', 'the processor releases EN_N: R3 pulls the gate up').release('U1.en').release('U1.sda')
    off.expect.settles(n['EN_N'], within_s=20e-6, to=4.4, after=on, reason='the load is off within 20 us of the release')
    lit = board.circuit.mode('module-on', reason='the module drives its output high').rail(n['GND'], 0).rail('U3.vout', 3.3, tol=0.05)
    lit.drive('U3.out', 'high').expect.level(n['LED_DRV'], above=2.5)
    return board
