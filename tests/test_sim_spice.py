# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Simulation (pcbdc.circuit.analyses, pcbdc.sim.spice). Without ngspice: deck text, names, corners, measurements on
canned waveforms, the three row outcomes, the cache, the rows when no simulator is found, and that compiling and
checking never start one. With ngspice (requires_ngspice): real decks against closed forms, the numerics check, the
soft-power latch fixture, and the DC operating point against pcbdc.circuit.solve on every fixture with modes.

Models here are generic textbook parameter sets written for these tests, not vendor models."""

import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc.board import At, Board, DesignError
from pcbdc.circuit import (
    Evidence,
    Graph,
    capacitor,
    diode,
    findings,
    ideal,
    nmos,
    resistor,
    spice_model,
    switch,
    with_model,
)
from pcbdc.circuit.analyses import content_key, simulating
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup
from pcbdc.project import Project
from pcbdc.sim import feedback, spice
from tests.support import requires_ngspice

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / 'tests' / 'project'
DESIGNS = PROJECT / 'designs'
EV = Evidence(
    'Maker', 'PART-T', 'fixture', source='test datasheet', reviewed='test review', checked=('pads', 'electrical')
)
DIODE_CARD = '.model D_TEXTBOOK D(IS=1e-14 N=1 RS=0.1)'  # a textbook silicon junction
NFET_CARD = '.model NFET_TEXTBOOK NMOS(LEVEL=1 VTO=1.5 KP=2)'  # a textbook level-1 n-channel part


def two(device=None, value='1k', kind=None):
    return Part(value, 'Interop:Quad', (1, 2), untyped=(1, 2), kind=kind, device=device)


def three(device):
    return Part('PART-T', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=device)


class Builder:
    """A small board of the fixture footprints, part by part."""

    def __init__(self, name, *nets):
        self.board = Board(
            name,
            outline=Outline(((0, 0), (90, 0), (90, 40), (0, 40))),
            stackup=Stackup(2),
            fabrication=Fabrication(),
            root=DESIGNS,
        )
        self.board.footprints_from('assets/fixture/footprints')
        self.n = {net: self.board.net(net) for net in nets}
        self.spot = iter(At(6 + 9 * (i % 9), 8 + 12 * (i // 9)) for i in range(27))

    def add(self, part, ref, *nets, mpn=None):
        self.board.add(part, ref, next(self.spot), 'fixture').pins(
            **{str(i): self.n[net] for i, net in enumerate(nets, 1)}
        )
        if mpn:
            self.board.sourcing(ref, manufacturer='Maker', mpn=mpn)
        return self


def rc(step_s=None, corner=(950.0, 1050.0), within_s=1.05e-3):
    """VIN (1 V) -> SW1 -> A -> R1 1k -> OUT -> C1 1 uF -> GND; and an AC analysis of IN -> R2 1k -> LP -> C2 159 nF."""
    b = Builder('rc_board', 'VIN', 'A', 'OUT', 'GND', 'IN', 'LP')
    b.add(two(switch(), 'SW'), 'SW1', 'VIN', 'A').add(two(value='1k', kind='resistor'), 'R1', 'A', 'OUT')
    b.add(two(value='1uF', kind='capacitor'), 'C1', 'OUT', 'GND')
    b.add(two(value='1k', kind='resistor'), 'R2', 'IN', 'LP').add(
        two(value='159nF', kind='capacitor'), 'C2', 'LP', 'GND'
    )
    n, c = b.n, b.board.circuit
    m = c.mode('up', reason='input applied').rail(n['VIN'], 1.0).rail(n['GND'], 0)
    t = c.transient('step', mode=m, stop_s=6e-3, step_s=step_s, start='zero')  # C1 empty at time 0
    t.state('SW1', 'closed', at_s=1e-3)
    t.expect.reaches(n['OUT'], 1 - math.exp(-1), within_s=within_s, after_s=1e-3, reason='one time constant')
    t.expect.value(n['OUT'], at_s=3e-3, between=(0.86, 0.87), reason='two time constants: 0.8647')
    f = c.ac('filter', mode=m, drive=n['IN'], start_hz=10, stop_hz=1e6)
    f.expect.corner(n['LP'], within_hz=corner, reason='1 / (2 pi R C) = 1001 Hz')
    f.expect.gain(n['LP'], at_hz=1e4, min_db=-20.5, max_db=-19.5, reason='a decade above: -20 dB')
    f.expect.phase(n['LP'], at_hz=1001, min_deg=-46, max_deg=-44)
    return b.board


def loaded(esr_ohms=None, srf_hz=None, max_ohm=0.06, evidence=EV):
    """VIN (1 V) -> R1 1k -> OUT -> C1 1 uF -> GND; a load step of 0.5 mA on OUT at 1 ms, and the impedance of OUT."""
    b = Builder('load_board', 'VIN', 'OUT', 'GND')
    b.add(two(value='1k', kind='resistor'), 'R1', 'VIN', 'OUT')
    b.add(two(value='1uF', kind='capacitor'), 'C1', 'OUT', 'GND', mpn='PART-T')
    if esr_ohms is not None or srf_hz is not None:
        b.board.device('C1', capacitor(esr_ohms=esr_ohms, srf_hz=srf_hz, evidence=evidence))
    n, c = b.n, b.board.circuit
    m = c.mode('up', reason='input applied').rail(n['VIN'], 1.0).rail(n['GND'], 0)
    t = c.transient('step', mode=m, stop_s=5e-3)
    t.load(n['OUT'], amps=0, to_a=5e-4, at_s=1e-3, rise_s=1e-6, reference=n['GND'])
    t.expect.value(n['OUT'], at_s=2e-3, between=(0.678, 0.690), reason='0.5 + 0.5 exp(-1) = 0.6839 V')
    t.expect.settles(n['OUT'], band=(0.49, 0.51), by_s=5e-3, reason='1 V - 0.5 mA x 1k')
    z = c.ac('pdn', mode=m, inject=n['OUT'], start_hz=1e3, stop_hz=1e8)
    z.expect.impedance(max_ohm=max_ohm, at_hz=1e7, reason='1 uF at 10 MHz: 15.9 mohm, plus its ESR')
    return b.board


SUPPLY_CAPS = (('C1', '100nF', 0.03, 0.4e-9), ('C2', '1uF', 0.01, 0.5e-9), ('C3', '10uF', 0.005, 0.6e-9))


def supply(source_ohms=0.02, source_henries=5e-9):
    """A supply entering at J1.1 (a connector pin) on VS, three capacitors of different values with their ESR and
    ESL from VS to GND, and the load U1 (a 1 Mohm stand-in for an IC's supply pins); the impedance seen at U1.1."""
    b = Builder('supply_board', 'VS', 'GND')
    b.add(two(value='CONN'), 'J1', 'VS', 'GND').add(two(value='1M', kind='resistor'), 'U1', 'VS', 'GND')
    for ref, value, esr, esl in SUPPLY_CAPS:
        b.add(two(value=value, kind='capacitor'), ref, 'VS', 'GND', mpn='PART-T')
        b.board.device(ref, capacitor(esr_ohms=esr, esl_henries=esl, evidence=EV))
    z = b.board.circuit.supply_impedance(
        'pdn', at='U1.1', source='J1.1', volts=3.3, ground=b.n['GND'], ohms=source_ohms, henries=source_henries,
        start_hz=1e5, stop_hz=1e8,
    )  # fmt: skip
    z.expect.impedance(max_ohm=1.0, at_hz=1e7, reason='the hand calculation below')
    return b.board


def parallel_impedance(f, source_ohms=0.02, source_henries=5e-9):
    """|Z| of the source, the three capacitors and U1 in parallel at f: the netlist's one node, by hand."""
    w = 2 * math.pi * f
    branches = [complex(source_ohms, w * source_henries), 1e6]
    for _, value, esr, esl in SUPPLY_CAPS:
        farads = dict(nF=1e-9, uF=1e-6)[value[-2:]] * float(value[:-2])
        branches.append(complex(esr, w * esl - 1 / (w * farads)))
    return abs(1 / sum(1 / z for z in branches))


def plan_of(board, name):
    graph = Graph(board.circuit.netlist())
    items = [i for i in board.intent['circuit_analyses'] if i['analysis']['name'] == name]
    return spice.Plan(graph, items[0]['analysis'], [i['params']['node'] for i in items]), graph, items


class Isolated(unittest.TestCase):
    """Every test with its own cache directory and the fixture project active."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ, PCBDC_CACHE_DIR=folder.name)
        patch.start()
        self.addCleanup(patch.stop)
        self.project = Project.open(PROJECT)
        context = self.project.activate()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def latch(self, **options):
        return self.project.module('circuit_latch_sim').build(**options)


# ---- without a simulator ----


class Decks(Isolated):
    def test_rc_deck_text(self):
        plan, _, _ = plan_of(rc(), 'step')
        self.assertEqual(plan.gaps, [])
        self.assertEqual(
            plan.deck(plan.corners()[0]),
            '\n'.join(
                [
                    'pcbdc rc_board: transient step, corner nominal',
                    '* mode up: input applied',
                    '* nets',
                    '*   n_A                      A',
                    '*   n_GND                    GND',
                    '*   n_OUT                    OUT',
                    '*   n_SW1_control            SW1.control',
                    '*   n_VIN                    VIN',
                    '* parts',
                    '*   C_C1                     C1',
                    '*   R_R1                     R1',
                    '*   S_SW1                    SW1',
                    '*   V_GND                    GND',
                    '*   V_SW1_control            SW1.control',
                    '*   V_VIN                    VIN',
                    'V_GND n_GND 0 DC 0',
                    'V_VIN n_VIN 0 DC 1',
                    'C_C1 n_OUT n_GND 1e-06',
                    'R_R1 n_A n_OUT 1000',
                    'S_SW1 n_VIN n_A n_SW1_control 0 SW_CONTACT',
                    'V_SW1_control n_SW1_control 0 PWL(0 0 0.001 0 0.001000006 1)',
                    '.model SW_CONTACT SW(VT=0.5 VH=0.1 RON=1m ROFF=1G)',
                    '.options reltol=0.001',
                    '.temp 25',
                    '.tran 6e-06 0.006 0 6e-06 uic',
                    '.save v(n_OUT)',
                    '.end',
                    '',
                ]
            ),
        )

    def test_refined_deck_and_ac_deck(self):
        plan, _, _ = plan_of(rc(), 'step')
        self.assertIn('.tran 6e-07 0.006 0 6e-07 uic\n', plan.deck(plan.corners()[0], refined=True))
        ac, _, _ = plan_of(rc(), 'filter')
        text = ac.deck(ac.corners()[0])
        self.assertIn('V_ac n_IN 0 DC 0 AC 1\n', text)
        self.assertIn('.ac dec 20 10 1000000\n', text)
        self.assertNotIn('R_R1', text)  # the transient's parts are not reached from LP
        self.assertIn('.options reltol=1e-05\n.temp 25\n.ac dec 80 10 1000000', ac.deck(ac.corners()[0], refined=True))

    def test_decks_are_deterministic(self):
        first, _, _ = plan_of(rc(), 'step')
        second, _, _ = plan_of(rc(), 'step')
        self.assertEqual([first.deck(c) for c in first.corners()], [second.deck(c) for c in second.corners()])

    def test_names_are_unique_without_case(self):
        names = spice.Names()
        self.assertEqual(
            [names.node(n) for n in ('3V3', '3v3', 'A-B', 'A_B', 'U1.3')],
            ['n_3V3', 'n_3v3_2', 'n_A_B', 'n_A_B_2', 'n_U1_3'],
        )
        self.assertEqual(names.element('R', 'R1'), 'R_R1')
        self.assertEqual(names.element('R', 'r1'), 'R_r1_2')
        self.assertEqual(dict(names.table())['n_3v3_2'], '3v3')

    def test_corners_come_from_declared_spreads_and_are_bounded(self):
        b = Builder('corner_board', 'V', 'X', 'GND')
        b.add(two(value='10k', kind='resistor'), 'R1', 'V', 'X').add(
            two(value='1uF', kind='capacitor'), 'C1', 'X', 'GND'
        )
        b.board.device('R1', resistor(tol=0.01))
        b.board.device('C1', capacitor(tol=0.1, derating=0.3))
        m = b.board.circuit.mode('on').rail(b.n['V'], 5.0, tol=0.05).rail(b.n['GND'], 0)
        b.board.circuit.transient('t', mode=m, stop_s=1e-3).expect.below(b.n['X'], 6)
        plan, _, _ = plan_of(b.board, 't')
        names = [c.name for c in plan.corners()]
        self.assertEqual(len(names), 1 + 2 * 3 + 2)
        self.assertEqual(names[:3], ['nominal', 'C1 farads low', 'C1 farads high'])
        self.assertAlmostEqual(plan.spreads['farads', 'C1'][0], 1e-6 * 0.9 * 0.7)
        low = next(c for c in plan.corners() if c.name == 'all low')
        self.assertIn('V_V n_V 0 DC 4.75', plan.deck(low))
        with mock.patch.dict(spice.SETTINGS, corners=5):
            self.assertEqual([c.name for c in plan.corners()], ['nominal', 'all low', 'all high'])
            self.assertIn('only nominal, all low and all high', plan.notes[-1])

    def test_missing_model_and_unknown_pin_are_gaps(self):
        from pcbdc.circuit import ic, port

        b = Builder('gap_board', 'V', 'X', 'Y', 'GND')
        b.add(two(diode(a=1, k=2)), 'D1', 'X', 'GND').add(two(value='1k', kind='resistor'), 'R1', 'V', 'X')
        chip = ic(
            dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), out=port(3, 'push_pull', supply='vdd', voh=(3.0, 0.004)))
        )
        b.add(three(chip), 'U1', 'V', 'GND', 'Y').add(two(value='1k', kind='resistor'), 'R2', 'Y', 'X')
        m = b.board.circuit.mode('on').rail(b.n['V'], 3.3).rail(b.n['GND'], 0)
        b.board.circuit.transient('t', mode=m, stop_s=1e-3).expect.below(b.n['X'], 1)
        plan, _, _ = plan_of(b.board, 't')
        reasons = ' '.join(g['reason'] for g in plan.gaps)
        self.assertIn('D1 (diode) has no SPICE model', reasons)
        self.assertIn('U1.out: a push_pull port whose state mode on does not give', reasons)
        m.drive('U1.out', 'high')
        plan, _, _ = plan_of(b.board, 't')
        self.assertEqual([g['ref'] for g in plan.gaps], ['D1'])
        self.assertIn('R_U1_out_high n_Y n_V 75', plan.deck(plan.corners()[0]))  # (3.3 - 3.0) V / 4 mA

    def test_capacitor_parasitics_are_series_elements(self):
        plan, graph, _ = plan_of(loaded(esr_ohms=0.05, srf_hz=5e6), 'pdn')
        text = plan.deck(plan.corners()[0])
        self.assertIn(
            'C_C1 n_OUT n_C1_c 1e-06\nL_C1_esl n_C1_c n_C1_esr 1.01321184e-09\n', text
        )  # 1/((2 pi 5 MHz)^2 C)
        self.assertIn('R_C1_esr n_C1_esr n_GND 0.05\n', text)
        self.assertEqual(plan.ideal_capacitors, [])
        self.assertEqual([c['status'] for c in plan.claims], ['verified'])  # the parasitics rest on its evidence
        ideal, _, items = plan_of(loaded(), 'pdn')
        self.assertIn('C_C1 n_OUT n_GND 1e-06\n', ideal.deck(ideal.corners()[0]))
        self.assertIn('ideal capacitors C1', spice.ideal_note(items[0], ideal))
        with self.assertRaises(DesignError):
            capacitor(esl_henries=1e-9, srf_hz=1e6)
        with self.assertRaises(DesignError):
            capacitor(esr_ohms=-1)

    def test_a_supply_pin_sees_every_capacitor_on_its_rail(self):
        """The rail has a source impedance, so it is no ideal node: its capacitors and the load are in the deck,
        the source sits behind its stated impedance, and the row says everything is at one node."""
        plan, _, items = plan_of(supply(), 'pdn')
        self.assertEqual(plan.gaps, [])
        text = plan.deck(plan.corners()[0])
        for ref, _, esr, _ in SUPPLY_CAPS:
            self.assertIn(f'C_{ref} n_VS n_{ref}_c ', text)
            self.assertIn(f'R_{ref}_esr n_{ref}_esr n_GND {esr:g}', text)
        self.assertIn('R_U1 n_VS n_GND 1000000', text)
        self.assertIn('V_VS n_VS_source 0 DC 3.3\nR_VS_source n_VS_source n_VS_inner 0.02\n', text)
        self.assertIn('I_ac 0 n_VS DC 0 AC 1', text)
        self.assertEqual(plan.on_rails, {'C1', 'C2', 'C3', 'U1'})
        self.assertIn('its 3 capacitors (C1, C2, C3) and its source sit in parallel at one node', plan.parallel[0])
        self.assertEqual(items[0]['analysis']['mode']['rails'], {'GND': [0, 0.0], 'J1.1': [3.3, 0.0]})

    def test_supply_impedance_declares_in_two_lines(self):
        board = supply()
        item = board.intent['circuit_analyses'][0]
        self.assertEqual(item['id'], 'circuit:sim:pdn:impedance:VS')
        self.assertEqual((item['analysis']['inject'], item['analysis']['at']), ('VS', 'U1.1'))
        self.assertEqual(item['analysis']['impedances'], {'J1.1': [0.02, 5e-9]})
        b = Builder('unbound', 'VS', 'GND')
        b.add(two(value='CONN'), 'J1', 'VS', 'GND')
        b.board.add(two(value='1M', kind='resistor'), 'U1', At(80, 30), 'fixture')
        with self.assertRaises(DesignError):
            b.board.circuit.supply_impedance('z', at='U1.1', source='J1.1', volts=3.3, ground=b.n['GND'], ohms=0.02,
                                             start_hz=1, stop_hz=10)  # fmt: skip

    def test_a_rail_without_source_impedance_still_ends_the_walk(self):
        """An ideal rail: parts across it change nothing and stay out of the deck, as before."""
        board = loaded()
        plan, _, _ = plan_of(board, 'step')
        self.assertEqual(plan.on_rails, set())
        self.assertEqual(plan.parallel, [])

    def test_load_stimulus_deck(self):
        board = loaded()
        board.circuit.transient('pulse', mode=board.circuit.mode('m').rail(board.nets['VIN'], 1.0), stop_s=1e-3).load(
            'C1.1', amps=1e-3, to_a=2e-3, at_s=1e-4, rise_s=1e-6, for_s=2e-4
        ).expect.below(board.nets['OUT'], 2)
        plan, _, _ = plan_of(board, 'step')
        self.assertIn('I_load1_OUT n_OUT n_GND PWL(0 0 0.001 0 0.001001 0.0005)\n', plan.deck(plan.corners()[0]))
        self.assertEqual(plan.gaps, [])
        pulse, _, _ = plan_of(board, 'pulse')
        self.assertIn(
            'I_load1_C1_1 n_OUT 0 PWL(0 0.001 0.0001 0.001 0.000101 0.002 0.0003 0.002 0.000301 0.001)\n',
            pulse.deck(pulse.corners()[0]),
        )
        t = board.circuit.transient('t3', mode=board.circuit.mode('m2').rail(board.nets['VIN'], 1.0), stop_s=1e-3)
        for wrong in (dict(amps=1, for_s=1e-4), dict(amps=1, to_a=2, at_s=2e-3), dict(amps=1, rise_s=-1)):
            with self.assertRaises(DesignError):
                t.load(board.nets['OUT'], **wrong)
        a = board.circuit.ac(
            'a2',
            mode=board.circuit.mode('m3').rail(board.nets['VIN'], 1.0),
            inject=board.nets['OUT'],
            start_hz=1,
            stop_hz=10,
        )
        with self.assertRaises(DesignError):
            a.load(board.nets['OUT'], amps=1, to_a=2)

    def test_declarations_are_validated(self):
        board = rc()
        m = board.circuit.mode('x').rail(board.nets['VIN'], 1.0)
        with self.assertRaises(DesignError):
            board.circuit.transient('bad', mode=m, stop_s=0)
        t = board.circuit.transient('t2', mode=m, stop_s=1e-3)
        with self.assertRaises(DesignError):
            t.expect.value(board.nets['OUT'], at_s=2e-3, between=(0, 1))
        with self.assertRaises(DesignError):
            board.circuit.ac('a', mode=m, start_hz=1, stop_hz=10)
        a = board.circuit.ac('a', mode=m, drive=board.nets['IN'], start_hz=1, stop_hz=10)
        with self.assertRaises(DesignError):
            a.expect.impedance(max_ohm=1, at_hz=5)
        with self.assertRaises(DesignError):
            spice_model('.model X D(IS=1e-14)\n.model Y D(IS=1e-15)', source='two cards')
        model = spice_model(DIODE_CARD, source='textbook')
        self.assertEqual(
            (model['kind'], model['name'], model['type'], model['reviewed']), ('model', 'D_TEXTBOOK', 'D', '')
        )
        with self.assertRaises(DesignError):
            spice_model('.subckt X a b\n.ends', source='no pins')
        self.assertEqual(spice_model('.subckt X a b\nR1 a b 1\n.ends', source='s', pins=('a', 'b'))['pins'], ['a', 'b'])


def wave(t0, t1, n, f):
    ts = [t0 + (t1 - t0) * k / (n - 1) for k in range(n)]
    return ts, [f(t) for t in ts]


class Measurements(unittest.TestCase):
    def test_transient_measures(self):
        t, v = wave(0, 6e-3, 601, lambda t: 0 if t < 1e-3 else 1 - math.exp(-(t - 1e-3) / 1e-3))
        m = feedback.measure('reaches', dict(volts=1 - math.exp(-1), within_s=1.05e-3, after_s=1e-3), t, v)
        self.assertAlmostEqual(m.value, 1e-3, delta=1e-5)
        self.assertTrue(m.ok)
        self.assertFalse(feedback.measure('reaches', dict(volts=2, within_s=1, after_s=0), t, v).ok)
        self.assertAlmostEqual(
            feedback.measure('below', dict(volts=1.0, after_s=0), t, v).slack, math.exp(-5), places=3
        )
        self.assertFalse(feedback.measure('above', dict(volts=0.5, after_s=0), t, v).ok)
        self.assertTrue(feedback.measure('above', dict(volts=0.5, after_s=2e-3), t, v).ok)
        settles = feedback.measure('settles', dict(band=[0.95, 1.05], by_s=5e-3), t, v)
        self.assertAlmostEqual(settles.value, 1e-3 + 1e-3 * math.log(20), delta=2e-5)
        self.assertAlmostEqual(
            feedback.measure('value', dict(at_s=3e-3, between=[0.86, 0.87]), t, v).value, 0.8647, places=3
        )

    def test_ac_measures(self):
        f = [10 ** (1 + k / 20) for k in range(101)]
        v = [[(1 / complex(1, x / 1000)).real, (1 / complex(1, x / 1000)).imag] for x in f]
        corner = feedback.measure('corner', dict(within_hz=[950, 1050], drop_db=3.0), f, v)
        self.assertAlmostEqual(corner.value, 997.6, delta=5)
        gain = feedback.measure('gain', dict(at_hz=1e4, min_db=-20.5, max_db=-19.5), f, v)
        self.assertAlmostEqual(gain.value, -20.04, places=1)
        self.assertTrue(gain.ok)
        self.assertAlmostEqual(feedback.measure('phase', dict(at_hz=1000, max_deg=0), f, v).value, -45, delta=0.5)
        band = feedback.measure('gain', dict(band=[10, 100], min_db=-0.1), f, v)
        self.assertTrue(band.ok)
        z = feedback.measure('impedance', dict(band=[100, 1000], max_ohm=0.9), f, v)
        self.assertFalse(z.ok)

    def test_numerics_check(self):
        base, fine = feedback.Measure(1.0e-3, True, 0.05e-3, ''), feedback.Measure(1.02e-3, True, 0.03e-3, '')
        self.assertFalse(spice.settled(base, fine))  # moved 0.02 ms against 0.05 ms of slack
        self.assertTrue(spice.settled(base, feedback.Measure(1.005e-3, True, 0.045e-3, '')))
        self.assertFalse(spice.settled(base, feedback.Measure(1.2e-3, False, -0.15e-3, '')))

    def test_raw_files(self):
        text = '\n'.join(
            [
                'Title: x',
                'Plotname: AC Analysis',
                'Flags: complex',
                'No. Variables: 2',
                'No. Points: 2',
                'Variables:',
                '\t0\tfrequency\tfrequency grid=3',
                '\t1\tv(n_out)\tvoltage',
                'Values:',
                ' 0\t1.0e+01,0.0e+00',
                '\t1.0e+00,-1.0e-02',
                ' 1\t1.0e+02,0.0e+00',
                '\t9.9e-01,-1.0e-01',
            ]
        )
        found = spice.pick(spice.parse_raw(text), ['n_out'])
        self.assertEqual(found['scale'], [10.0, 100.0])
        self.assertEqual(found['vectors']['n_out'][1], [0.99, -0.1])
        self.assertTrue(found['complex'])


def canned(volts):
    """A stand-in for spice.simulate: per saved node a function of time (scaled by the rail factor of the deck)."""

    def simulate(solver, text, vectors):
        scale = float(text.split('V_VBAT n_VBAT 0 DC ')[1].split()[0]) / 3.7 if 'V_VBAT n_VBAT 0 DC ' in text else 1.0
        step = 1e-5 if 'refined' in text.splitlines()[0] else 1e-4
        t = [k * step for k in range(int(0.2 / step) + 1)]
        return dict(
            ok=True, scale=t, vectors={n.lower(): [volts[n](x) * scale for x in t] for n in vectors}, complex=False
        )

    return simulate


LATCH = dict(
    n_VOUT=lambda t: 0.0 if t < 0.0105 else 3.69,
    n_HOLD=lambda t: 0.0 if t < 0.01 else 3.69 * (1 - math.exp(-(t - 0.01) / 0.01)),
    n_GATE=lambda t: 3.7 if t < 0.01 else 0.0,
)
FAKE = spice.Solver('library', __file__)


class Outcomes(Isolated):
    def run_latch(self, board, volts=LATCH, calls=None):
        def counted(*args):
            if calls is not None:
                calls.append(args[1])
            return canned(volts)(*args)

        with (
            mock.patch.object(spice, 'find', return_value=FAKE),
            mock.patch.object(spice, 'version', return_value='test'),
            mock.patch.object(spice, 'simulate', side_effect=counted),
            simulating(),
        ):
            return {r['id']: r for r in findings(board) if 'analysis' in r['evidence']}

    def test_pass_fail_and_stored_verdict(self):
        rows = self.run_latch(self.latch())
        status = {i.split(':')[-2] + ':' + i.split(':')[-1]: r['status'] for i, r in rows.items()}
        self.assertEqual(
            status,
            {
                'reaches:VOUT': 'pass',
                'above:VOUT': 'pass',
                'settles:HOLD': 'pass',
                'below:VOUT': 'fail',
                'value:GATE': 'pass',
            },
        )
        below = rows['circuit:sim:latch:below:VOUT']
        self.assertIn('VOUT stays below 3.45 V: at most 4.059 V at corner VBAT volts high', below['reason'])
        self.assertEqual(len(below['evidence']['corners']), 9)
        self.assertEqual(below['evidence']['solver']['version'], 'test')
        reaches = rows['circuit:sim:latch:reaches:VOUT']
        self.assertIn('Q2 is simulated as an ideal approximation', reaches['reason'])
        # Outside simulating(), the stored verdict for the same content is the row; nothing is run.
        with mock.patch.object(spice, 'simulate', side_effect=AssertionError('no simulation here')):
            again = {r['id']: r for r in findings(self.latch()) if 'analysis' in r['evidence']}
        self.assertEqual({i: r['status'] for i, r in again.items()}, {i: r['status'] for i, r in rows.items()})

    def test_unreviewed_model_cannot_pass(self):
        rows = self.run_latch(self.latch(unreviewed=True))
        reaches = rows['circuit:sim:latch:reaches:VOUT']
        self.assertEqual(reaches['status'], 'unverified')
        self.assertIn('Q1: SPICE model PFET_TEXTBOOK (textbook level-1 parameters) is not reviewed', reaches['reason'])
        self.assertEqual(rows['circuit:sim:latch:below:VOUT']['status'], 'fail')  # a failure stays a failure
        part = next(r for r in findings(self.latch(unreviewed=True)) if r['id'] == 'circuit:part-evidence')
        self.assertIn('not reviewed', part['reason'])

    def test_numerics_move_makes_unverified(self):
        jumpy = dict(LATCH, n_VOUT=lambda t: 0.0 if t < 0.0105 else 3.69)
        jumpy['n_GATE'] = lambda t: 3.7 if t < 0.0101 else 0.0

        def simulate(solver, text, vectors):
            result = canned(jumpy)(solver, text, vectors)
            if 'refined' in text.splitlines()[0]:  # the finer run sees the edge later
                result['vectors']['n_vout'] = [0.0 if x < 0.0195 else 3.69 for x in result['scale']]
            return result

        with (
            mock.patch.object(spice, 'find', return_value=FAKE),
            mock.patch.object(spice, 'version', return_value='test'),
            mock.patch.object(spice, 'simulate', side_effect=simulate),
            simulating(),
        ):
            rows = {r['id']: r for r in findings(self.latch())}
        reaches = rows['circuit:sim:latch:reaches:VOUT']
        self.assertEqual(reaches['status'], 'unverified')
        self.assertIn('Numerics', reaches['reason'])
        self.assertIn('declare a smaller step_s', reaches['reason'])

    def test_cache_hit_and_invalidation(self):
        calls = []
        self.run_latch(self.latch(), calls=calls)
        first = len(calls)
        self.assertEqual(first, 18)  # 9 corners, each as declared and refined
        rows = self.run_latch(self.latch(), calls=calls)
        self.assertEqual(len(calls), first)
        self.assertEqual(rows['circuit:sim:latch:above:VOUT']['evidence']['reused'], 18)
        board = self.latch()
        board.device('R3', resistor(ohms=2000.0))
        self.run_latch(board, calls=calls)
        self.assertEqual(len(calls), 2 * first)

    def test_command_line(self):
        import contextlib
        import io

        out = io.StringIO()
        with (
            mock.patch.object(spice, 'find', return_value=FAKE),
            mock.patch.object(spice, 'version', return_value='test'),
            mock.patch.object(spice, 'simulate', side_effect=canned(LATCH)),
            contextlib.redirect_stdout(out),
        ):
            status = feedback.main(['circuit_latch_sim', '--analysis', 'latch'])
        lines = out.getvalue().splitlines()
        self.assertEqual(status, 0)  # the failing row is Soft
        self.assertTrue(lines[0].startswith('PASS       circuit:sim:latch:reaches:VOUT'), lines[0])
        self.assertIn('FAIL       circuit:sim:latch:below:VOUT', out.getvalue())
        self.assertEqual(lines[-1], '5 expectations: 4 pass, 1 fail, 0 unverified')

    def test_no_simulator_found(self):
        with mock.patch.object(spice, 'find', return_value=None), simulating():
            rows = [r for r in findings(self.latch()) if 'analysis' in r['evidence']]
        self.assertTrue(all(r['status'] == 'unverified' and 'ngspice not found' in r['reason'].lower() for r in rows))
        self.assertIn('PCBDC_NGSPICE', rows[0]['reason'])
        with mock.patch.dict(os.environ, PCBDC_NGSPICE='/nowhere/ngspice'):
            self.assertIsNone(spice.find())
            self.assertIn('PCBDC_NGSPICE=/nowhere/ngspice is not a file', spice.not_found())
        stored = [r for r in findings(self.latch()) if 'analysis' in r['evidence']]
        self.assertIn('ngspice not found', stored[0]['reason'].lower())  # the stored verdict says what happened

    def test_not_simulated_yet(self):
        rows = [r for r in findings(self.latch()) if 'analysis' in r['evidence']]
        self.assertEqual({r['status'] for r in rows}, {'unverified'})
        self.assertIn('run `pcbdc sim circuit_latch_sim`', rows[0]['reason'])
        part = next(r for r in findings(self.latch()) if r['id'] == 'circuit:part-evidence')
        self.assertEqual(part['status'], 'pass')  # not simulated is not a gap in part data

    def test_content_key_follows_the_board(self):
        board = self.latch()
        graph, item = Graph(board.circuit.netlist()), board.intent['circuit_analyses'][0]
        other = self.latch()
        other.device('C2', capacitor(farads=22e-6))
        self.assertEqual(content_key(graph, item), content_key(Graph(self.latch().circuit.netlist()), item))
        self.assertNotEqual(content_key(graph, item), content_key(Graph(other.circuit.netlist()), item))
        self.assertEqual(content_key(graph, item), content_key(graph, dict(item, source='elsewhere.py:1')))


class NeverDuringCompile(Isolated):
    def test_compile_and_check_never_run_a_simulator(self):
        from pcbdc.compiler import compile_design

        def refuse(*args, **kwargs):
            raise AssertionError('a simulator was started')

        with (
            tempfile.TemporaryDirectory() as store,
            mock.patch.dict(os.environ, PCBDC_ASSET_STORE=store, KICAD10_3DMODEL_DIR=store),
            mock.patch.object(spice, 'simulate', side_effect=refuse),
            mock.patch.object(spice, '_child', side_effect=refuse),
            mock.patch.object(spice, '_program', side_effect=refuse),
        ):
            self.latch().check()
            data, report = compile_design('circuit_latch_sim', project=PROJECT)
        import json

        rows = {r['id']: r for r in json.loads(data['intent_json'])['annotation_findings']}
        self.assertEqual(rows['circuit:sim:latch:below:VOUT']['status'], 'unverified')
        self.assertIn('pcbdc sim', rows['circuit:sim:latch:below:VOUT']['reason'])

    def test_board_without_analyses_has_no_analysis_records(self):
        board = self.project.module('circuit_mode_fixture').build()
        self.assertNotIn('circuit_analyses', board.intent)
        self.assertFalse(any('analysis' in r['evidence'] for r in findings(board)))


class Stackups(unittest.TestCase):
    def test_materials_are_optional_validated_and_emitted_when_set(self):
        plain = Stackup(4, dielectric_mm=(0.2104, 1.065, 0.2104)).to_dict()
        self.assertNotIn('dielectric_er', plain)
        full = Stackup(
            4,
            dielectric_mm=(0.2104, 1.065, 0.2104),
            dielectric_er=(4.4, 4.6, 4.4),
            loss_tangent=(0.02, 0.02, 0.02),
            mask_mm=0.015,
            mask_er=3.8,
        ).to_dict()
        self.assertEqual(full['dielectric_er'], [4.4, 4.6, 4.4])
        self.assertEqual((full['mask_mm'], full['mask_er']), (0.015, 3.8))
        for wrong in (
            dict(dielectric_er=(4.4,)),
            dict(loss_tangent=(0.02, -1, 0.02)),
            dict(mask_er=0.5),
            dict(mask_mm=0),
        ):
            with self.assertRaises(ValueError):
                Stackup(4, dielectric_mm=(0.2104, 1.065, 0.2104), **wrong).to_dict()


# ---- with ngspice ----


@requires_ngspice
class Real(Isolated):
    def simulate(self, board, only=None):
        with simulating(only):
            return {r['id']: r for r in findings(board) if 'analysis' in r['evidence']}

    def test_rc_step_against_the_closed_form(self):
        rows = self.simulate(rc(), ['step'])
        reaches = rows['circuit:sim:step:reaches:OUT']
        self.assertEqual(reaches['status'], 'pass', reaches['reason'])
        self.assertAlmostEqual(reaches['evidence']['corners'][0]['value'], 1e-3, delta=1e-5)  # tau = R C
        self.assertEqual(rows['circuit:sim:step:value:OUT']['status'], 'pass')
        self.assertTrue(reaches['evidence']['solver']['version'])

    def test_rc_low_pass(self):
        rows = self.simulate(rc(), ['filter'])
        for name in ('corner', 'gain', 'phase'):
            found = rows[f'circuit:sim:filter:{name}:LP']
            self.assertEqual(found['status'], 'pass', found['reason'])
        self.assertAlmostEqual(rows['circuit:sim:filter:corner:LP']['evidence']['corners'][0]['value'], 1001, delta=10)
        failing = self.simulate(rc(corner=(1100.0, 1200.0)), ['filter'])
        self.assertEqual(failing['circuit:sim:filter:corner:LP']['status'], 'fail')

    def test_diode_clamp(self):
        b = Builder('clamp_board', 'V5', 'X', 'V3', 'GND')
        b.add(two(value='1k', kind='resistor'), 'R1', 'V5', 'X')
        model = spice_model(DIODE_CARD, source='textbook silicon junction', reviewed='test review')
        b.add(two(with_model(diode(a=1, k=2, evidence=EV), model), 'PART-T'), 'D1', 'X', 'V3', mpn='PART-T')
        m = b.board.circuit.mode('on').rail(b.n['V5'], 5.0).rail(b.n['V3'], 3.3).rail(b.n['GND'], 0)
        t = b.board.circuit.transient('clamp', mode=m, stop_s=1e-3)
        t.expect.below(b.n['X'], 4.1, reason='clamped one junction above 3.3 V')
        t.expect.above(b.n['X'], 3.7)
        rows = self.simulate(b.board)
        self.assertEqual({r['status'] for r in rows.values()}, {'pass'}, [r['reason'] for r in rows.values()])

    def test_mosfet_switch(self):
        b = Builder('fet_board', 'V5', 'D', 'G', 'GND')
        b.add(two(value='1k', kind='resistor'), 'R1', 'V5', 'D').add(
            two(value='100k', kind='resistor'), 'R2', 'G', 'GND'
        )
        b.add(two(switch(), 'SW'), 'SW1', 'V5', 'G')
        model = spice_model(NFET_CARD, source='textbook level-1 parameters', reviewed='test review')
        b.add(three(with_model(nmos(g=1, s=2, d=3, evidence=EV), model)), 'Q1', 'G', 'GND', 'D', mpn='PART-T')
        m = b.board.circuit.mode('on').rail(b.n['V5'], 5.0).rail(b.n['GND'], 0)
        t = b.board.circuit.transient('switch', mode=m, stop_s=2e-3)
        t.state('SW1', 'closed', at_s=1e-3)
        t.expect.value(b.n['D'], at_s=0.5e-3, between=(4.9, 5.1), reason='off: no drain current')
        t.expect.below(b.n['D'], 0.2, after_s=1.5e-3, reason='on: 5 mA through about 0.08 ohm')
        rows = self.simulate(b.board)
        self.assertEqual({r['status'] for r in rows.values()}, {'pass'}, [r['reason'] for r in rows.values()])

    def test_load_step_on_an_rc_source_against_the_closed_form(self):
        rows = self.simulate(loaded(), ['step'])
        value = rows['circuit:sim:step:value:OUT']
        self.assertEqual(value['status'], 'pass', value['reason'])
        self.assertAlmostEqual(value['evidence']['corners'][0]['value'], 0.5 + 0.5 * math.exp(-1), delta=2e-3)
        self.assertEqual(rows['circuit:sim:step:settles:OUT']['status'], 'pass')

    def test_capacitor_esr_raises_the_impedance(self):
        ideal = self.simulate(loaded(max_ohm=0.03), ['pdn'])['circuit:sim:pdn:impedance:OUT']
        self.assertEqual(ideal['status'], 'pass', ideal['reason'])
        self.assertIn('ideal capacitors C1', ' '.join(ideal['evidence']['notes']))
        real = self.simulate(loaded(esr_ohms=0.05, max_ohm=0.03), ['pdn'])['circuit:sim:pdn:impedance:OUT']
        self.assertEqual(real['status'], 'fail', real['reason'])
        self.assertAlmostEqual(
            real['evidence']['corners'][0]['value'], math.hypot(0.05, 1 / (2 * math.pi * 10)), delta=1e-3
        )

    def test_supply_pin_impedance_against_the_parallel_network(self):
        row = self.simulate(supply())['circuit:sim:pdn:impedance:VS']
        self.assertEqual(row['status'], 'pass', row['reason'])
        measured = row['evidence']['corners'][0]['value']
        print(
            f'\nsupply pin at 10 MHz: simulated {measured * 1e3:.3f} mohm, by hand {parallel_impedance(1e7) * 1e3:.3f}'
        )
        self.assertAlmostEqual(measured, parallel_impedance(1e7), delta=parallel_impedance(1e7) * 1e-3)
        self.assertIn('sit in parallel at one node', row['reason'])

    def test_coarse_step_is_flagged(self):
        """With 10 us of slack, a 1.5 ms step moves the crossing by more than a quarter of it; the default does not."""
        rows = self.simulate(rc(step_s=1.5e-3, within_s=1.01e-3), ['step'])
        reaches = rows['circuit:sim:step:reaches:OUT']
        self.assertEqual(reaches['status'], 'unverified', reaches['reason'])
        self.assertIn('Numerics', reaches['reason'])
        fine = self.simulate(rc(within_s=1.01e-3), ['step'])['circuit:sim:step:reaches:OUT']
        self.assertEqual(fine['status'], 'pass', fine['reason'])

    def test_latch_fixture(self):
        rows = self.simulate(self.latch())
        status = {i.split(':', 3)[3]: r['status'] for i, r in rows.items()}
        self.assertEqual(
            status,
            {
                'reaches:VOUT': 'pass',
                'above:VOUT': 'pass',
                'settles:HOLD': 'pass',
                'below:VOUT': 'fail',
                'value:GATE': 'pass',
            },
            {i: r['reason'] for i, r in rows.items()},
        )
        unreviewed = self.simulate(self.latch(unreviewed=True))
        self.assertEqual(unreviewed['circuit:sim:latch:above:VOUT']['status'], 'unverified')

    def test_both_ways_agree_where_both_exist(self):
        """The library and the program give the same result for one deck (only where both are installed)."""
        plan, _, _ = plan_of(rc(), 'step')
        text, ways = plan.deck(plan.corners()[0]), {}
        library = next((p for p in spice.KICAD_LIBRARIES if os.path.isfile(p)), None)
        if library:
            ways['library'] = spice.Solver('library', library)
        if spice.shutil.which('ngspice'):
            ways['program'] = spice.Solver('program', spice.shutil.which('ngspice'))
        if not ways:
            self.skipTest('only a solver named by PCBDC_NGSPICE')
        found = {}
        for way, solver in ways.items():
            result = spice.simulate(solver, text, plan.saved())
            self.assertTrue(result['ok'], result.get('error'))
            found[way] = feedback.measure(
                'value', dict(at_s=3e-3, between=[0, 1]), result['scale'], result['vectors']['n_out']
            ).value
            self.assertAlmostEqual(found[way], 1 - math.exp(-2), places=3)
            self.assertRegex(spice.version(solver), r'^\d+')

    def test_dc_operating_point_against_solve(self):
        """Where solve.py and ngspice both decide a node of a fixture's mode, they agree within 2 % or 20 mV.
        Junctions and channels take ideal approximations of their stated data here. solve.py holds a conducting
        junction at a fixed forward voltage (its stated range gives the corners); ngspice follows the exponential
        law of the approximation, calibrated at 1 mA or i_f. Where only that differs, the ngspice value lies within
        solve.py's corner range: those nodes are printed, not hidden."""
        from pcbdc.circuit.devices import Device
        from pcbdc.circuit.solve import solve

        compared, differ, ranged, per = 0, [], [], {}
        for name in (
            'circuit_mode_fixture',
            'circuit_timing_fixture',
            'circuit_docs_fixture',
            'circuit_option_fixture',
        ):
            board = self.project.module(name).build()
            netlist = board.circuit.netlist()
            for ref, d in list(netlist.devices.items()):
                if d.kind in ('diode', 'nmos', 'pmos', 'npn', 'pnp') and 'spice' not in d.props:
                    netlist.devices[ref] = Device(
                        d.kind, d.roles, {**d.props, 'spice': ideal('cross-check')}, d.evidence
                    )
            graph = Graph(netlist)
            modes = {i['mode']['name']: i['mode'] for i in board.intent.get('circuit_modes', [])}
            for mode in modes.values():
                for node in sorted(n for n in board.nets if n not in graph.rails):
                    ours = solve(graph, mode, nodes=[node])
                    if ours['gaps'] or node not in ours['nodes'] or not ours['samples']:
                        continue
                    theirs = spice.operating_point(graph, mode, [node])
                    if node not in theirs['volts']:
                        continue
                    a, b = ours['samples'][0]['volts'][node], theirs['volts'][node]
                    low, high = ours['nodes'][node]
                    compared += 1
                    per[name] = per.get(name, 0) + 1
                    said = f'{name} {mode["name"]} {node}: solve {a:.4f} V ({low:.4f}..{high:.4f}), ngspice {b:.4f} V'
                    if abs(a - b) <= max(0.02 * abs(a), 0.02):
                        continue
                    (ranged if low - 0.02 <= b <= high + 0.02 else differ).append(said)
        print(
            f'\nDC cross-check: {compared} nodes compared {per}; within solve.py corners only: {ranged}; differ: {differ}'
        )
        self.assertGreater(compared, 5)
        self.assertEqual(differ, [])


if __name__ == '__main__':
    unittest.main()
