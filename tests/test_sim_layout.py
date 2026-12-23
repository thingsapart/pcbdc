# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SPICE with layout parasitics (pcbdc.sim.extract and the layout path of pcbdc.sim.spice).

Without tools: the network built from canned geometry (as kicad_worker.extract_copper returns it) against the
closed forms, merging series runs, opens, the deck with the copper inserted, the transmission-line criterion, row
ids, cache keys, the unverified reasons and the run stage. With a routed board, KiCad and ngspice (host): three
cross-checks on a small routed fixture: (a) the DC drop SPICE computes on the extracted resistances against the
power audit's own bound, (b) a straight two-pad net over a plane against the closed forms, (c) the impedance at a
supply pin with and without layout, with the series resonance predicted from the extracted loop inductance."""

import json
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pcbdc.board import At, Board
from pcbdc.circuit import Graph
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup
from pcbdc.sim import extract, feedback, spice
from pcbdc.transmission import line_on, stack_of
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]
DESIGNS = ROOT / 'tests' / 'project' / 'designs'
MM = 1_000_000
FOUR = dict(copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2, 1.0, 0.2), dielectric_er=(4.3, 4.5, 4.3))
RHO = 1.7241e-8 * (1 + 0.00393 * 5)  # copper at 25 C, the default temperature of a mode


def two(value, kind):
    return Part(value, 'Interop:Quad', (1, 2), untyped=(1, 2), kind=kind)


def decoupling_board(stop_hz=1e9):
    """U1 (a 1 Mohm stand-in for an IC's supply pins) and C1 100 nF on P and GND; ground stated at U1.2, 1 A
    injected at U1.1."""
    b = Board('decouple', outline=Outline(((0, 0), (40, 0), (40, 20), (0, 20))), stackup=Stackup(4, **FOUR),
              fabrication=Fabrication(), root=DESIGNS)  # fmt: skip
    b.footprints_from('assets/fixture/footprints')
    n = {k: b.net(k) for k in ('P', 'GND')}
    b.add(two('1M', 'resistor'), 'U1', At(10, 10), 'f').pins(**{'1': n['P'], '2': n['GND']})
    b.add(two('100nF', 'capacitor'), 'C1', At(30, 10), 'f').pins(**{'1': n['P'], '2': n['GND']})
    m = b.circuit.mode('on', reason='supply pins').rail('U1.2', 0)
    z = b.circuit.ac('pdn', mode=m, inject=n['P'], at='U1.1', start_hz=1e5, stop_hz=stop_hz)
    z.expect.impedance(max_ohm=0.1, at_hz=1e6, reason='decoupling target')
    return b


def point(x, y):
    return [x * MM, y * MM]


def track(id, a, b, layer=0, width=0.3, planes=(None, 1)):
    return dict(id=id, a=point(*a), b=point(*b), width=round(width * MM), layer=layer, arc=False,
                planes=list(planes), decided=True)  # fmt: skip


def pad(id, ref, number, x, y):
    return dict(id=id, ref=ref, pad=number, at=point(x, y), size=[800000, 800000], drill=0, layers=[0])


def via(id, x, y):
    return dict(id=id, at=point(x, y), drill=300000, diameter=600000, layers=[0, 1, 2, 3])


def geometry(p_tracks=None, p_contacts=None):
    """P from U1.1 round a bend to C1.1 on F.Cu over the In1.Cu plane; GND from each pad down a via to the plane."""
    return dict(
        layers=['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'],
        copper_nm=[35000, 17500, 17500, 35000],
        board_thickness_nm=1600000,
        reference=[None, 'GND', None, None],
        nets=dict(
            P=dict(
                pads=[pad('u1', 'U1', '1', 9, 9), pad('c1', 'C1', '1', 29, 9)],
                tracks=p_tracks
                or [
                    track('t1', (9, 9), (9, 5)),
                    track('t2', (9, 5), (29, 5)),
                    track('t3', (29, 5), (29, 9)),
                ],  # fmt: skip
                vias=[],
                zones=[],
                contacts=p_contacts or [['t1', 'u1'], ['t1', 't2'], ['t2', 't3'], ['c1', 't3']],
            ),
            GND=dict(
                pads=[pad('u2', 'U1', '2', 11, 9), pad('c2', 'C1', '2', 31, 9)],
                tracks=[track('g1', (11, 9), (11, 11)), track('g2', (31, 9), (31, 11))],
                vias=[via('v1', 11, 11), via('v2', 31, 11)],
                zones=[dict(id='z:1', name='gnd', layer=1)],
                contacts=[['g1', 'u2'], ['g1', 'v1'], ['g2', 'c2'], ['g2', 'v2'], ['v1', 'z:1'], ['v2', 'z:1']],
            ),
        ),
    )


def canned(geo=None):
    return extract.Layout(Path('board.kicad_pcb'), 'ab' * 32, geo or geometry(), stack_of(Stackup(4, **FOUR).to_dict()))


def layout_plan(board, layout):
    graph = Graph(board.circuit.netlist())
    items = board.intent['circuit_analyses']
    return extract.LayoutPlan(graph, items[0]['analysis'], [i['params']['node'] for i in items], layout), graph, items


class Network(unittest.TestCase):
    def test_straight_run_against_the_closed_forms(self):
        # (b) without KiCad: 28 mm of 0.3 mm track, 1 oz, 0.2 mm over the plane, merged into one branch.
        net = canned().net('P')
        self.assertEqual(len(net.branches), 1)
        branch = net.branches[0]
        line = line_on(stack_of(Stackup(4, **FOUR).to_dict()), 0, None, 1, 0.3)
        length = 28e-3
        self.assertAlmostEqual(branch.ohms, RHO * length / (0.3e-3 * 35e-6), delta=1e-9)
        self.assertAlmostEqual(branch.henries, line.z0 * math.sqrt(line.er_eff) / 299792458.0 * length, delta=1e-15)
        self.assertAlmostEqual(branch.farads[('GND', 1)], math.sqrt(line.er_eff) / (299792458.0 * line.z0) * length)
        self.assertAlmostEqual(branch.delay_s, math.sqrt(line.er_eff) / 299792458.0 * length)
        self.assertAlmostEqual(branch.z0, line.z0)
        self.assertEqual(sorted(branch.sources), ['t1', 't2', 't3'])
        self.assertEqual(sorted((branch.a, branch.b)), ['pad:C1.1', 'pad:U1.1'])

    def test_ground_through_vias_to_the_plane(self):
        net = canned().net('GND')
        self.assertEqual(net.zones, {1: 'via:v1:1'})  # the plane is one node, joined with the vias' In1 nodes
        self.assertEqual(len(net.branches), 2)  # pad -> track -> via -> plane, twice; the via stubs below dropped
        for branch in net.branches:
            self.assertTrue(branch.estimate)  # via inductance is an estimate
            self.assertEqual(branch.farads, {})  # no capacitance to its own plane
            expected = extract.via_inductance(0.2e-3 + 35e-6 / 2 + 17.5e-6 / 2, 150e-6)
            self.assertGreater(branch.henries, expected)

    def test_track_ending_on_another_splits_it_and_opens_are_found(self):
        tracks = [track('t1', (9, 9), (29, 9)), track('t2', (19, 9), (19, 4))]
        geo = geometry(tracks, [['t1', 'u1'], ['t1', 'c1'], ['t1', 't2']])
        geo['nets']['P']['pads'].append(pad('x', 'X1', '1', 19, 4))
        geo['nets']['P']['contacts'].append(['t2', 'x'])
        net = canned(geo).net('P')
        self.assertEqual(len(net.branches), 3)  # a T: three branches meet at the split point
        self.assertEqual(net.opens, [])
        geo = geometry([track('t1', (9, 9), (20, 9))], [['t1', 'u1']])
        self.assertEqual(canned(geo).net('P').opens, [['C1.1'], ['U1.1']])

    def test_without_a_plane_the_inductance_is_estimated(self):
        geo = geometry([track('t1', (9, 9), (29, 9), planes=(None, None))], [['t1', 'u1'], ['t1', 'c1']])
        branch = canned(geo).net('P').branches[0]
        self.assertTrue(branch.estimate)
        self.assertEqual(branch.farads, {})
        self.assertIsNone(branch.z0)
        # Rosa's bar by hand: 2e-7 H/m x 20 mm x (ln(2 x 20 / 0.335) + 0.5 + 0.2235 x 0.335 / 20) = 21.1 nH.
        self.assertAlmostEqual(branch.henries, 21.15e-9, delta=0.05e-9)

    def test_estimates(self):
        # Goldfarb and Pucel tend, for a barrel long against its radius, to mu0 h / (2 pi) (ln(2 h / r) - 1.5): about
        # 12 % below the partial inductance of a free straight wire, mu0 h / (2 pi) (ln(2 h / r) - 1) (Grover 1946),
        # 8.6 nH for 10 mm of r = 0.1 mm.
        wire = 2e-7 * 10e-3 * (math.log(200) - 1)
        self.assertAlmostEqual(extract.via_inductance(10e-3, 0.1e-3), 2e-7 * 10e-3 * (math.log(200) - 1.5), delta=5e-11)
        self.assertTrue(0.85 * wire < extract.via_inductance(10e-3, 0.1e-3) < 0.92 * wire)
        self.assertAlmostEqual(
            extract.layer_heights(stack_of(Stackup(4, **FOUR).to_dict()))[1], 35e-6 + 0.2e-3 + 8.75e-6
        )


class Decks(unittest.TestCase):
    def test_copper_in_the_deck(self):
        plan, _, _ = layout_plan(decoupling_board(), canned())
        self.assertEqual(plan.gaps, [])
        text = plan.deck(plan.corners()[0])
        self.assertIn('* layout: board.kicad_pcb sha256 abababababab', text)
        self.assertIn('C_C1 n_P_pad_C1_1 n_GND_pad_C1_2 1e-07', text)  # parts at their pads
        self.assertIn('V_GND n_GND_pad_U1_2 0 DC 0', text)  # ground where the mode states it
        self.assertIn('I_ac 0 n_P_pad_U1_1 DC 0 AC 1', text)  # the source at at=
        self.assertIn('T_P_0 ', text)  # 163 ps of line against a 350 ps edge (0.35 / 1 GHz): a line
        self.assertEqual(plan.saved(), ['n_P_pad_U1_1'])

    def test_a_rail_enters_at_its_pin_and_the_source_sits_at_at(self):
        """P stated as a rail at C1.1 behind a source impedance, 1 A injected at U1.1: the rail's source is written
        at C1.1's pad, the AC source at U1.1's, the capacitor between them, and nothing is said to sit at one node."""
        b = decoupling_board(stop_hz=1e8)
        analysis = b.intent['circuit_analyses'][0]['analysis']
        analysis['mode']['rails']['C1.1'] = [3.3, 0.0]
        analysis['impedances'] = {'C1.1': [0.02, 5e-9]}
        plan, _, _ = layout_plan(b, canned())
        self.assertEqual(plan.gaps, [])
        text = plan.deck(plan.corners()[0])
        self.assertIn('L_P_source n_P_inner n_P_pad_C1_1 5e-09', text)
        self.assertIn('I_ac 0 n_P_pad_U1_1 DC 0 AC 1', text)
        self.assertIn('C_C1 n_P_pad_C1_1 n_GND_pad_C1_2 1e-07', text)
        self.assertEqual(plan.parallel, [])
        self.assertEqual(plan.probes('P'), [('U1.1', 'P~' + canned().net('P').pads['U1.1'])])

    def test_short_against_the_edge_is_lumped(self):
        plan, _, _ = layout_plan(decoupling_board(stop_hz=1e8), canned())
        text = plan.deck(plan.corners()[0])
        self.assertNotIn('T_P_0', text)
        self.assertIn('L_P_0 ', text)
        self.assertEqual(text.count('\nC_P_0_'), 2)  # half the line's capacitance at each end

    def test_a_source_without_a_pin_keeps_its_net_ideal(self):
        b = decoupling_board()
        b.intent['circuit_analyses'][0]['analysis'].pop('at')
        plan, _, _ = layout_plan(b, canned())
        self.assertNotIn('P', plan.copper)
        self.assertIn('P: a source sits on it at no stated pin', ' '.join(plan.notes))

    def test_open_net_is_a_gap(self):
        plan, _, _ = layout_plan(decoupling_board(), canned(geometry([track('t1', (9, 9), (20, 9))], [['t1', 'u1']])))
        self.assertIn('P is not connected on the saved board', plan.gaps[0]['reason'])

    def test_layout_rows_are_their_own(self):
        board = decoupling_board()
        _, graph, items = layout_plan(board, canned())
        unavailable = extract.Unavailable(Path('x.kicad_pcb'), 'cd' * 32, 'the layout could not be read: no KiCad')
        with mock.patch.object(spice, 'find', return_value=spice.Solver('program', '/bin/true')):
            rows = spice.Analysis(graph, items, unavailable).rows()
        self.assertEqual(rows[0]['id'], 'circuit:sim:pdn:impedance:P:layout:cdcdcdcdcdcd')
        self.assertEqual(rows[0]['status'], 'unverified')
        self.assertIn('no KiCad', rows[0]['reason'])
        with mock.patch.object(spice, 'find', return_value=None):
            rows = spice.Analysis(graph, items, canned()).rows()
        self.assertEqual(rows[0]['id'], 'circuit:sim:pdn:impedance:P:layout:abababababab')
        self.assertIn('ngspice', rows[0]['reason'])

    def test_cache_keys_follow_the_board(self):
        plan, _, _ = layout_plan(decoupling_board(), canned())
        other = canned()
        other.sha256 = 'ef' * 32
        second, _, _ = layout_plan(decoupling_board(), other)
        corner = plan.corners()[0]
        solver = dict(way='program', path='ngspice', version='45', size=1)
        self.assertNotEqual(spice.cache_key(solver, plan.deck(corner)), spice.cache_key(solver, second.deck(corner)))
        self.assertNotEqual(extract.geometry_key('ab' * 32), extract.geometry_key('ef' * 32))

    def test_netlist_decks_are_unchanged_by_at(self):
        board = decoupling_board()
        graph = Graph(board.circuit.netlist())
        item = board.intent['circuit_analyses'][0]
        plain = spice.Plan(graph, item['analysis'], [item['params']['node']])
        self.assertIn('I_ac 0 n_P DC 0 AC 1', plain.deck(plain.corners()[0]))


class CommandLine(unittest.TestCase):
    def test_layout_flag(self):
        row = dict(id='circuit:sim:pdn:impedance:P:layout:abababababab', status='fail', reason='0.9 ohm')
        board = SimpleNamespace(intent=dict(requirements=[dict(id='circuit:sim:pdn:impedance:P', cls='hard')]))
        with (
            mock.patch.object(spice, 'run', return_value=[row]) as run,
            mock.patch.object(feedback, '_built', return_value=board),
            mock.patch.object(feedback, '_attributions', return_value=[]),
            mock.patch('builtins.print'),
        ):
            status = feedback.main(['decouple', '--layout', 'out/decouple/seed-1'])
        self.assertEqual(run.call_args.kwargs['layout'], 'out/decouple/seed-1')
        self.assertEqual(status, 1)  # a hard expectation that fails on the layout


class Stage(unittest.TestCase):
    def test_recipe_option_is_off_and_adds_rows_when_on(self):
        from pcbdc import flow

        self.assertFalse(flow.Recipe().layout_sim)
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'bundle'
            bundle.mkdir()
            intent = dict(requirements=[dict(id='circuit:sim:pdn:impedance:P', cls='hard', text='t', check='netlist')])
            (bundle / 'design.json').write_text(json.dumps(dict(intent_json=json.dumps(intent))))
            case = flow.Case(flow.Recipe(layout_sim=True), {}, None, Path(tmp), 'b', 1, bundle)
            case.retained = dict(check=dict(raw_report=str(Path(tmp) / 'final.drc.json'), requirements=[],
                                            blocking_requirements=[]))  # fmt: skip
            row = dict(id='circuit:sim:pdn:impedance:P:layout:ab', status='fail', reason='too high', evidence={})
            with mock.patch('pcbdc.sim.extract.evaluate_layout', return_value=[row]) as evaluate:
                flow.simulate_layout(case)
        self.assertEqual(evaluate.call_args[0][1].name, 'final.kicad_pcb')
        check = case.retained['check']
        self.assertEqual(check['blocking_requirements'][0]['id'], row['id'])
        self.assertEqual(check['requirements'][0]['check'], 'layout-sim')
        self.assertEqual(case.report['layout_simulation']['rows'][0]['status'], 'fail')


# ---- on the host: a routed fixture, KiCad and ngspice ----

SOURCE = """from pcbdc import Board, Fabrication, Outline, Stackup
from pcbdc.board import At
from pcbdc.functions import Part


def part(value, kind=None, pins=(1, 2)):
    return Part(value, 'Interop:Quad' if len(pins) == 2 else 'Interop:Pad', pins, untyped=pins, kind=kind)


def build():
    b = Board('layoutsim', outline=Outline(((0, 0), (60, 0), (60, 30), (0, 30))),
              stackup=Stackup(4, copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2, 1.0, 0.2),
                              dielectric_er=(4.3, 4.5, 4.3)),
              fabrication=Fabrication())
    b.footprints_from('footprints')
    n = {k: b.net(k) for k in ('PWR', 'GND', 'VDD', 'S', 'RTN')}
    b.plane(n['GND'], layer='In1.Cu')
    for ref, value, kind, at, nets in [
        ('J1', 'CONN', None, (6, 6), ('PWR', 'GND')), ('R1', '10', 'resistor', (50, 6), ('PWR', 'RTN')),
        ('R2', '0R', 'resistor', (54, 10), ('RTN', 'GND')),
        ('U1', '1M', 'resistor', (20, 16), ('VDD', 'GND')), ('C1', '100nF', 'capacitor', (32, 16), ('VDD', 'GND')),
        ('J2', 'CONN', None, (10, 25), ('S', None)), ('J3', 'CONN', None, (45, 25), ('S', None)),
    ]:
        pins = tuple(range(1, len([x for x in nets if x]) + 1))
        b.add(part(value, kind, pins), ref, At(*at), 'fixture').pins(**{str(i): n[x] for i, x in enumerate(nets, 1) if x})
    b.route_net(n['PWR'], layers=['F.Cu'], width_mm=0.2)
    b.route_net(n['VDD'], layers=['F.Cu'], width_mm=0.3)
    b.route_net(n['S'], layers=['F.Cu'], width_mm=0.3)
    b.impedance(n['S'], ohms=55, tolerance_pct=10, reason='a 55 ohm line over the In1 plane')
    b.power_source('J1.1', volts=3.3, capacity_a=1.0)
    b.power_load('R1.1', 0.33)
    b.ampacity(reason='the drop cross-check needs the power audit')
    dc = b.circuit.mode('dc', reason='load on').rail('J1.1', 3.3).rail('J1.2', 0)
    t = b.circuit.transient('dc', mode=dc, stop_s=1e-6)
    t.expect.above(n['RTN'], -0.1, reason='the return of the load')
    on = b.circuit.mode('on', reason='supply pins').rail('U1.2', 0)
    z = b.circuit.ac('pdn', mode=on, inject=n['VDD'], at='U1.1', start_hz=1e5, stop_hz=1e9, points=40)
    z.expect.impedance(max_ohm=0.1, at_hz=1e8, reason='decoupling target at 100 MHz')
    return b
"""


def path_henries(copper, start, goal):
    """The inductance along the copper from one pad to another: the least sum of branch henries (parallel copper
    would lower it a little; the hand estimate keeps to one path)."""
    import heapq

    best, queue = {copper.pads[start]: 0.0}, [(0.0, copper.pads[start])]
    while queue:
        cost, node = heapq.heappop(queue)
        if node == copper.pads[goal]:
            return cost
        for b in copper.branches:
            if node in (b.a, b.b):
                other = b.b if node == b.a else b.a
                if cost + b.henries < best.get(other, math.inf):
                    best[other] = cost + b.henries
                    heapq.heappush(queue, (cost + b.henries, other))
    raise AssertionError(f'no copper from {start} to {goal}')


@requires('flatc', 'native', 'kicad', 'ngspice')
class Routed(unittest.TestCase):
    """One routed, exported and KiCad-checked fixture for the three cross-checks."""

    @classmethod
    def setUpClass(cls):
        from pcbdc.check import check_kicad, export_kicad
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database
        from pcbdc.project import Project

        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.env = mock.patch.dict(os.environ, PCBDC_CACHE_DIR=str(root / 'cache'))
        cls.env.start()
        (root / 'boards').mkdir()
        (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
        assets = root / 'assets/footprints/Interop'
        assets.mkdir(parents=True)
        for name in ('Quad', 'Pad'):
            shutil.copy2(DESIGNS / f'assets/fixture/footprints/Interop/{name}.kicad_mod', assets / f'{name}.kicad_mod')
        (root / 'boards/layoutsim.py').write_text(SOURCE)
        bundle = root / 'bundle'
        write_bundle('layoutsim', bundle, project=root)
        with Database(bundle) as db, db.candidate() as candidate:
            candidate.place(seconds=2, seed=1)
            candidate.route(seconds=5, predicates=1_000_000)
            cls.pcb = bundle / 'routed.kicad_pcb'
            export_kicad(candidate, cls.pcb)
            cls.check = check_kicad(cls.pcb)
        project = Project.open(root)
        with project.activate():
            cls.board = project.module('layoutsim').build()
        cls.layout = extract.read_layout(cls.pcb, cls.board.stackup.to_dict(), cls.board.intent)
        cls.graph = Graph(cls.board.circuit.netlist())
        cls.items = {}
        for item in cls.board.intent['circuit_analyses']:
            cls.items.setdefault(item['analysis']['name'], []).append(item)
        cls.solver = spice.find()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp.cleanup()

    def run_plan(self, plan, corner=None):
        text = plan.deck(corner or plan.corners()[0])
        result, _ = spice.cached_run(self.solver, text, plan.saved())
        self.assertTrue(result['ok'], f'{result.get("error")}\n{text}')
        return result

    def test_routed_and_checked(self):
        self.assertEqual(self.check['missing_connection_records'], 0, self.check.get('blocking_requirements'))
        self.assertIsInstance(self.layout, extract.Layout)

    def test_impedance_on_the_saved_board(self):
        row = next(r for r in self.check['requirements'] if r['id'] == 'impedance:S')
        print(f'\nimpedance:S on the saved board: {row["status"]}: {row["reason"]}')
        self.assertEqual(row['status'], 'pass')
        self.assertGreaterEqual(row['evidence']['in_window_fraction'], 0.9)
        self.assertNotIn(row, self.check['blocking_requirements'])

    def test_a_dc_drop_against_the_power_audit(self):
        # (a) The audit bounds the copper resistance from J1.1 to R1.1 from above (it charges every pad and neck it
        # passes in full); SPICE on the extracted network gives the network's own resistance, which may only be
        # lower: 0.5 x bound <= R_spice <= bound, at the same copper temperature.
        analysis = dict(self.items['dc'][0]['analysis'], kind='op')
        plan = extract.LayoutPlan(self.graph, analysis, ['PWR', 'RTN'], self.layout)
        self.assertEqual(plan.gaps, [])
        result = self.run_plan(plan)
        volts = {
            label: result['vectors'][plan.names.node(node).lower()][0]
            for net in ('PWR', 'RTN')
            for label, node in plan.probes(net)
        }
        drop = volts['J1.1'] - volts['R1.1']
        current = (volts['R1.1'] - volts['R1.2']) / 10.0  # the load's current, from its own pads
        spice_ohms = drop / current
        case = self.check['connectivity']['power']['cases'][0]
        branch = next(b for b in case['branches'] if b.get('resistance_ohm'))
        audit_ohms = (
            branch['resistance_ohm'] * (1 + 0.00393 * (25 - 20)) / (1 + 0.00393 * (case['copper_temperature_c'] - 20))
        )
        print(
            f'\n(a) PWR J1.1 -> R1.1: SPICE {spice_ohms * 1e3:.2f} mohm, power audit bound {audit_ohms * 1e3:.2f} mohm'
        )
        self.assertLessEqual(spice_ohms, audit_ohms * 1.001)
        self.assertGreaterEqual(spice_ohms, 0.5 * audit_ohms)

    def test_the_run_stage_evaluates_the_compiled_design(self):
        design = json.loads((self.pcb.parent / 'design.json').read_text())
        rows = extract.evaluate_layout(design, self.pcb)
        self.assertEqual(sorted(r['id'].partition(':layout:')[0] for r in rows), sorted(
            i['id'] for items in self.items.values() for i in items))  # fmt: skip
        self.assertTrue(all(r['id'].endswith(self.layout.sha256[:12]) for r in rows))
        status = {r['id'].partition(':layout:')[0]: r['status'] for r in rows}
        self.assertEqual(status['circuit:sim:pdn:impedance:VDD'], 'fail')

    def test_b_straight_net_against_the_closed_forms(self):
        copper = self.layout.net('S')
        self.assertEqual(copper.opens, [])
        data = self.layout.geometry['nets']['S']
        length = sum(math.dist(t['a'], t['b']) for t in data['tracks']) * 1e-9
        line = line_on(self.layout.stack, 0, None, 1, 0.3)
        r = sum(b.ohms for b in copper.branches)
        l = sum(b.henries for b in copper.branches)
        c = sum(sum(b.farads.values()) for b in copper.branches)
        d = sum(b.delay_s for b in copper.branches)
        print(f'\n(b) S: {length * 1e3:.2f} mm, R {r * 1e3:.2f} mohm, L {l * 1e9:.2f} nH, C {c * 1e12:.3f} pF, '
              f'delay {d * 1e12:.1f} ps, Z0 {math.sqrt(l / c):.1f} ohm (closed form {line.z0:.1f})')  # fmt: skip
        self.assertAlmostEqual(r, RHO * length / (0.3e-3 * 35e-6), delta=r * 1e-6)
        self.assertAlmostEqual(l, line.henries_per_m * length, delta=l * 1e-6)
        self.assertAlmostEqual(c, line.farads_per_m * length, delta=c * 1e-6)
        self.assertAlmostEqual(d, line.delay_s_per_m * length, delta=d * 1e-6)

    def test_c_decoupling_resonance_from_the_loop_inductance(self):
        items = self.items['pdn']
        analysis = items[0]['analysis']
        netlist = spice.Plan(self.graph, analysis, ['VDD'])
        laid = extract.LayoutPlan(self.graph, analysis, ['VDD'], self.layout)
        self.assertEqual(laid.gaps, [])
        curves = []
        for plan in (netlist, laid):
            result = self.run_plan(plan)
            alias = plan.names.node(plan.probes('VDD')[0][1]).lower()
            curves.append([(f, abs(feedback._complex(v))) for f, v in zip(result['scale'], result['vectors'][alias])])
        plain, routed = curves
        self.assertTrue(all(b[1] <= a[1] * 1.0001 for a, b in zip(plain, plain[1:])))  # netlist: 1/(wC) falls
        supply, ground = self.layout.net('VDD'), self.layout.net('GND')
        loop = path_henries(supply, 'U1.1', 'C1.1') + path_henries(ground, 'C1.2', 'U1.2')
        predicted = 1 / (2 * math.pi * math.sqrt(loop * 100e-9))
        found = min(routed, key=lambda p: p[1])[0]
        print(f'\n(c) loop {loop * 1e9:.2f} nH: series resonance predicted {predicted / 1e6:.2f} MHz, '
              f'simulated {found / 1e6:.2f} MHz')  # fmt: skip
        self.assertAlmostEqual(found, predicted, delta=predicted * 0.15)
        with mock.patch.object(spice, 'find', return_value=self.solver):
            plain_row = spice.Analysis(self.graph, items).rows()[0]
            layout_row = spice.Analysis(self.graph, items, self.layout).rows()[0]
        print('\n'.join(feedback.summary([plain_row, layout_row])))
        self.assertEqual(plain_row['status'], 'pass')
        self.assertEqual(layout_row['status'], 'fail')  # the loop inductance: about 2 pi 100 MHz L >> 0.1 ohm
        self.assertIn(':layout:', layout_row['id'])
        self.assertEqual(layout_row['evidence']['layout']['sha256'], self.layout.sha256)


SUPPLY_SOURCE = """from pcbdc import Board, Fabrication, Outline, Stackup
from pcbdc.board import At
from pcbdc.circuit import Evidence, capacitor
from pcbdc.functions import Part

EV = Evidence('Maker', 'PART-T', 'fixture', source='test datasheet', reviewed='test review',
              checked=('pads', 'electrical'))
CAPS = dict(C1=('100nF', 14), C2=('1uF', 30), C3=('10uF', 48))   # near the load, half way, by the source


def build(values=None):
    b = Board('supplysim', outline=Outline(((0, 0), (60, 0), (60, 20), (0, 20))),
              stackup=Stackup(4, copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2, 1.0, 0.2),
                              dielectric_er=(4.3, 4.5, 4.3)),
              fabrication=Fabrication())
    b.footprints_from('footprints')
    n = {k: b.net(k) for k in ('VS', 'GND')}
    b.plane(n['GND'], layer='In1.Cu')
    quad = lambda value, kind=None: Part(value, 'Interop:Quad', (1, 2), untyped=(1, 2), kind=kind)
    b.add(quad('CONN'), 'J1', At(55, 10), 'fixture').pins(**{'1': n['VS'], '2': n['GND']})
    b.add(quad('1M', 'resistor'), 'U1', At(8, 10), 'fixture').pins(**{'1': n['VS'], '2': n['GND']})
    for ref, (value, x) in CAPS.items():
        b.add(quad((values or {}).get(ref, value), 'capacitor'), ref, At(x, 10), 'fixture').pins(
            **{'1': n['VS'], '2': n['GND']})
        b.sourcing(ref, manufacturer='Maker', mpn='PART-T')
        b.device(ref, capacitor(esr_ohms=0.01, esl_henries=0.5e-9, evidence=EV))
    b.route_net(n['VS'], layers=['F.Cu'], width_mm=0.3)
    z = b.circuit.supply_impedance('pdn', at='U1.1', source='J1.1', volts=3.3, ground='U1.2', ohms=0.02,
                                   henries=5e-9, start_hz=1e5, stop_hz=1e8)
    z.expect.impedance(max_ohm=1.0, at_hz=5e7, reason='the routed copper decides it')
    return b
"""


@requires('flatc', 'native', 'kicad', 'ngspice')
class RoutedSupply(unittest.TestCase):
    """A supply entering at J1.1, three capacitors along the track to the load U1: with the routed copper, a
    capacitor near the pin matters more than one by the source."""

    @classmethod
    def setUpClass(cls):
        from pcbdc.check import export_kicad
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database
        from pcbdc.project import Project

        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.env = mock.patch.dict(os.environ, PCBDC_CACHE_DIR=str(root / 'cache'))
        cls.env.start()
        (root / 'boards').mkdir()
        (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
        assets = root / 'assets/footprints/Interop'
        assets.mkdir(parents=True)
        shutil.copy2(DESIGNS / 'assets/fixture/footprints/Interop/Quad.kicad_mod', assets / 'Quad.kicad_mod')
        (root / 'boards/supplysim.py').write_text(SUPPLY_SOURCE)
        bundle = root / 'bundle'
        write_bundle('supplysim', bundle, project=root)
        with Database(bundle) as db, db.candidate() as candidate:
            candidate.place(seconds=2, seed=1)
            candidate.route(seconds=5, predicates=1_000_000)
            cls.pcb = bundle / 'routed.kicad_pcb'
            export_kicad(candidate, cls.pcb)
        cls.project = Project.open(root)
        with cls.project.activate():
            cls.module = cls.project.module('supplysim')
            board = cls.module.build()
        cls.layout = extract.read_layout(cls.pcb, board.stackup.to_dict(), board.intent)
        cls.solver = spice.find()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp.cleanup()

    def impedance(self, values=None, layout=True, at_hz=5e7):
        with self.project.activate():
            board = self.module.build(values)
        graph = Graph(board.circuit.netlist())
        items = board.intent['circuit_analyses']
        analysis = items[0]['analysis']
        plan = (
            extract.LayoutPlan(graph, analysis, ['VS'], self.layout) if layout else spice.Plan(graph, analysis, ['VS'])
        )
        self.assertEqual(plan.gaps, [])
        result, _ = spice.cached_run(self.solver, plan.deck(plan.corners()[0]), plan.saved())
        self.assertTrue(result['ok'], result.get('error'))
        alias = plan.names.node(plan.probes('VS')[0][1]).lower()
        found = min(zip(result['scale'], result['vectors'][alias]), key=lambda p: abs(math.log(p[0] / at_hz)))
        return abs(feedback._complex(found[1])), plan

    def test_the_far_capacitor_matters_less_than_the_near_one(self):
        both, plan = self.impedance()
        self.assertIn('C1', plan.on_rails | set(plan.owners))
        self.assertEqual(plan.parallel, [])  # the copper separates them: nothing is said to sit at one node
        without_near, _ = self.impedance(dict(C1='1pF'))
        without_far, _ = self.impedance(dict(C3='1pF'))
        netlist, plain = self.impedance(layout=False)
        print(
            f'\nsupply pin at 50 MHz: netlist {netlist * 1e3:.1f} mohm, layout {both * 1e3:.1f} mohm, '
            f'without the near C1 {without_near * 1e3:.1f}, without the far C3 {without_far * 1e3:.1f}'
        )
        self.assertIn('sit in parallel at one node', ' '.join(plain.notes))
        self.assertGreater(both, netlist)  # the copper adds inductance between the pin and every capacitor
        self.assertGreater(without_near - both, 2 * abs(without_far - both))


if __name__ == '__main__':
    unittest.main()
