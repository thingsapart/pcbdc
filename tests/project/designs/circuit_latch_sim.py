"""Soft-power latch for the simulation tests (tests/test_sim_spice.py, docs/simulation.md). A p-channel switch Q1
connects VBAT to VOUT; R1 holds its gate GATE at VBAT, so it is off. Pressing the button SW1 pulls GATE to ground:
Q1 conducts, VOUT rises, and through R2 into C1 the node HOLD rises until Q2 (n-channel) conducts and holds GATE low
after the button is released. R3 is the load, C2 the output capacitor.

Not a *_fixture.py: its compiled output includes stored simulation verdicts, which tests/test_golden_compile.py
must not depend on. The models are generic textbook parameter sets written for this fixture, not vendor models."""

from pathlib import Path

from pcbdc.board import At, Board
from pcbdc.circuit import Evidence, capacitor, ideal, nmos, pmos, resistor, spice_model, switch, with_model
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup

REVIEWED = dict(
    source='fixture datasheet: pinning and limits', reviewed='fixture review', checked=('pads', 'electrical')
)
EV = {mpn: Evidence('Maker', mpn, 'fixture', **REVIEWED) for mpn in ('PFET-L', 'NFET-L', 'BTN-1')}
# A textbook level-1 p-channel card (not a vendor model): threshold -1.5 V, 23 mohm at Vgs -3.7 V.
PFET_CARD = '.model PFET_TEXTBOOK PMOS(LEVEL=1 VTO=-1.5 KP=20 LAMBDA=0.01)'
PFET_MODEL = spice_model(
    PFET_CARD, source='textbook level-1 parameters written for the fixture', reviewed='fixture review'
)
PFET = Part(
    'PFET-L',
    'Interop:Bus3',
    (1, 2, 3),
    untyped=(1, 2, 3),
    device=with_model(
        pmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), vgs_on=3.0, rds_on=0.05, evidence=EV['PFET-L']), PFET_MODEL
    ),
)
NFET = Part(
    'NFET-L',
    'Interop:Bus3',
    (1, 2, 3),
    untyped=(1, 2, 3),
    device=with_model(
        nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), vgs_on=3.0, rds_on=2.0, evidence=EV['NFET-L']),
        ideal('only its threshold matters: it pulls a 100k gate pull-up low'),
    ),
)
BUTTON = Part('BTN-1', 'Interop:Quad', (1, 2), untyped=(1, 2), device=switch(evidence=EV['BTN-1']))


def R(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))


def C(value):
    return Part(value, 'Interop:Quad', (1, 2), kind='capacitor', untyped=(1, 2))


def build(unreviewed=False):
    board = Board(
        'circuit_latch_sim',
        outline=Outline(((0, 0), (90, 0), (90, 40), (0, 40))),
        stackup=Stackup(2),
        fabrication=Fabrication(),
        root=Path(__file__).parent,
    )
    board.footprints_from('assets/fixture/footprints')
    n = {name: board.net(name) for name in ('VBAT', 'GND', 'GATE', 'VOUT', 'HOLD')}
    spots = iter(At(6 + 9 * i, 8) for i in range(9))

    def add(part, ref, *nets):
        board.add(part, ref, next(spots), 'fixture').pins(**{str(i): net for i, net in enumerate(nets, 1)})

    add(PFET, 'Q1', n['GATE'], n['VBAT'], n['VOUT'])
    add(NFET, 'Q2', n['HOLD'], n['GND'], n['GATE'])
    add(BUTTON, 'SW1', n['GATE'], n['GND'])
    add(R('100k'), 'R1', n['VBAT'], n['GATE'])
    add(R('10k'), 'R2', n['VOUT'], n['HOLD'])
    add(C('1uF'), 'C1', n['HOLD'], n['GND'])
    add(R('1k'), 'R3', n['VOUT'], n['GND'])
    add(C('10uF'), 'C2', n['VOUT'], n['GND'])
    for ref, mpn in (('Q1', 'PFET-L'), ('Q2', 'NFET-L'), ('SW1', 'BTN-1')):
        board.sourcing(ref, manufacturer='Maker', mpn=mpn)
    board.device('R2', resistor(tol=0.05))
    board.device('C1', capacitor(tol=0.1, derating=0.2))
    if unreviewed:
        board.device('Q1', with_model(PFET.device, spice_model(PFET_CARD, source='textbook level-1 parameters')))

    on = (
        board.circuit.mode('on', reason='battery in, button pressed once')
        .rail(n['VBAT'], 3.7, tol=0.1)
        .rail(n['GND'], 0)
    )
    t = board.circuit.transient('latch', mode=on, stop_s=0.2, step_s=1e-4, start='zero')
    t.pulse('SW1', at_s=0.01, for_s=0.05)
    t.expect.reaches(n['VOUT'], 3.0, within_s=0.01, after_s=0.01, reason='the load is up while the button is held')
    t.expect.above(n['VOUT'], 3.0, after_s=0.1, reason='stays on after the button is released')
    t.expect.settles(n['HOLD'], band=(3.0, 4.2), by_s=0.1, reason='the hold node is high well before the end')
    t.expect.below(n['VOUT'], 3.45, cls='soft', reason='deliberately failing: VBAT itself is 3.7 V')
    t.expect.value(n['GATE'], at_s=0.005, between=(3.0, 4.2), reason='off before the button is pressed')
    return board
