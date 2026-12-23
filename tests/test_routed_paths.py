# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Datasheet needs judged by their routed copper (pcbdc.sim.extract Parts 8 and 9, path_mm and loop_nh in
pcbdc.circuit.support; docs/circuit/datasheets.md section 5).

Without tools: paths through canned geometry (as kicad_worker.extract_copper returns it) against the closed forms,
a detour that a pad distance would pass, a path through vias, the return through a plane and a broken one, loop
limits that pass and fail, an unreadable layout and a stackup without materials, measurements without a judgement,
the declarations at compile time, the run stage, the check's placeholder row and the summary lines. With KiCad and
the native engine: tests/test_sim_layout.py's routed fixtures read the same copper; this file needs neither."""

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import flow
from pcbdc.board import DesignError, Hard, Soft
from pcbdc.check import requirement_verdicts
from pcbdc.circuit import Device, bypass, series, support
from pcbdc.diagnose import support_copper
from pcbdc.physical import Stackup
from pcbdc.project import Project
from pcbdc.sim import extract
from pcbdc.transmission import line_on, stack_of

from tests.test_sim_layout import FOUR, RHO, pad, track, via

FIXTURE = Project.open(Path(__file__).parent / 'project').module('circuit_support_fixture')
ID = 'circuit:support:U1:vdd'
GND_ONLY = dict(pads=[pad('u2', 'U1', '2', 10, 12), pad('c2', 'C1', '2', 12, 12)], tracks=[], vias=[], zones=[],
                contacts=[])  # fmt: skip


def bare(id, a, b, layer=0):
    """A track with no plane above or below it: its inductance is Rosa's bar."""
    return track(id, a, b, layer=layer, planes=(None, None))


def geometry(p_tracks, p_contacts, gnd=None, p_vias=()):
    """U1.1 at (10, 10) and C1.1 at (12, 10) on P, 2 mm apart; U1.2 at (10, 12) and C1.2 at (12, 12) on GND."""
    return dict(
        layers=['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'],
        copper_nm=[35000, 17500, 17500, 35000],
        board_thickness_nm=1600000,
        reference=[None, 'GND', None, None],
        nets=dict(
            P=dict(pads=[pad('u1', 'U1', '1', 10, 10), pad('c1', 'C1', '1', 12, 10)], tracks=p_tracks,
                   vias=list(p_vias), zones=[], contacts=p_contacts),
            GND=gnd or GND_ONLY,
        ),
    )  # fmt: skip


DIRECT = ([bare('t1', (10, 10), (12, 10))], [['t1', 'u1'], ['t1', 'c1']])
DETOUR = (
    [bare('t1', (10, 10), (10, 0)), bare('t2', (10, 0), (12, 0)), bare('t3', (12, 0), (12, 10))],
    [['t1', 'u1'], ['t1', 't2'], ['t2', 't3'], ['t3', 'c1']],
)
TRACKED_RETURN = dict(GND_ONLY, tracks=[bare('g1', (12, 12), (10, 12))], contacts=[['g1', 'c2'], ['g1', 'u2']])
PLANE_RETURN = dict(
    GND_ONLY,
    vias=[via('va', 10, 12), via('vb', 12, 12)],
    zones=[dict(id='z:1', name='gnd', layer=1)],
    contacts=[['u2', 'va'], ['c2', 'vb'], ['va', 'z:1'], ['vb', 'z:1']],
)


def layout(geo, stack=None):
    return extract.Layout(Path('board.kicad_pcb'), 'ab' * 32, geo, stack or stack_of(Stackup(4, **FOUR).to_dict()))


def bar(mm, layer=0):
    return extract.bar_inductance(mm * 1e-3, 0.3e-3, (35e-6 if layer in (0, 3) else 17.5e-6))


def design(level='must', **limits):
    """A compiled design in miniature: U1 (P on pad 1, GND on pad 2) and C1 across them, bound to U1.1."""
    item = dict(id=ID, ref='U1', name='vdd', what='bypass', to='U1.2', pins=['U1.1'], bound={'U1.1': 'C1'},
                level=level, source='MCU-1 datasheet 6.1', **limits)  # fmt: skip
    if 'loop_nh' in limits:
        item.setdefault('returns', 'U1.2')
    cls = Hard if level == 'must' else Soft
    requirements = [dict(id=f'{ID}@1:{s}', cls=cls, text='t', check='routed-path') for s in ('path', 'loop')]
    intent = dict(circuit_support=[item], requirements=requirements)
    pads = [dict(component=0, number='1', net=0), dict(component=0, number='2', net=1),
            dict(component=1, number='1', net=0), dict(component=1, number='2', net=1)]  # fmt: skip
    return dict(components=[dict(reference='U1'), dict(reference='C1')], nets=[dict(name='P'), dict(name='GND')],
                pads=pads, intent_json=json.dumps(intent))  # fmt: skip


def judged(geo, stack=None, **limits):
    found = extract.support_paths(design(**limits), 'board.kicad_pcb', layout(geo, stack))
    return {r['id'].rpartition(':')[2]: r for r in found['rows']}, found['measured']


class Paths(unittest.TestCase):
    def test_a_direct_track_over_a_plane_against_the_closed_forms(self):
        geo = geometry([track('t1', (10, 10), (30, 10))], [['t1', 'u1'], ['t1', 'c1']])
        geo['nets']['P']['pads'][1]['at'] = [30_000_000, 10_000_000]
        path = layout(geo).route('P', 'U1.1', 'C1.1')
        line = line_on(stack_of(Stackup(4, **FOUR).to_dict()), 0, None, 1, 0.3)
        self.assertAlmostEqual(path.length_m, 20e-3)
        self.assertAlmostEqual(path.ohms, RHO * 20e-3 / (0.3e-3 * 35e-6), delta=1e-9)
        self.assertAlmostEqual(path.henries, line.henries_per_m * 20e-3, delta=1e-15)
        self.assertTrue(path.complete)
        self.assertFalse(path.estimate)
        self.assertEqual((path.nodes[0], path.nodes[-1]), ('pad:U1.1', 'pad:C1.1'))
        self.assertIn('20.0 mm of copper from U1.1 to C1.1 on P (1 track)', path.words())

    def test_a_bare_track_is_rosas_bar(self):
        path = layout(geometry(*DIRECT)).route('P', 'U1.1', 'C1.1')
        self.assertAlmostEqual(path.henries, bar(2), delta=1e-15)
        self.assertTrue(path.estimate)

    def test_the_shortest_of_two_ways_is_taken(self):
        tracks, contacts = DETOUR[0] + [bare('t9', (10, 10), (12, 10))], DETOUR[1]
        path = layout(geometry(tracks, contacts + [['t9', 'u1'], ['t9', 'c1']])).route('P', 'U1.1', 'C1.1')
        self.assertAlmostEqual(path.length_m, 2e-3)
        self.assertEqual(path.branches[0].sources, ['t9'])

    def test_a_path_through_vias_counts_their_barrels(self):
        tracks = [bare('t1', (10, 10), (10, 5)), bare('t2', (10, 5), (12, 5), layer=3), bare('t3', (12, 5), (12, 10))]
        contacts = [['t1', 'u1'], ['t1', 'v1'], ['v1', 't2'], ['t2', 'v2'], ['v2', 't3'], ['t3', 'c1']]
        lay = layout(geometry(tracks, contacts, p_vias=[via('v1', 10, 5), via('v2', 12, 5)]))
        path = lay.route('P', 'U1.1', 'C1.1')
        heights = extract.layer_heights(lay.stack, lay.geometry)
        spans = [heights[k + 1] - heights[k] for k in range(3)]
        self.assertAlmostEqual(path.length_m, 12e-3 + 2 * sum(spans), delta=1e-12)
        barrel = sum(extract.via_inductance(s, 150e-6) for s in spans)
        self.assertAlmostEqual(path.henries, 2 * bar(5) + bar(2, 3) + 2 * barrel, delta=1e-15)
        self.assertIn('3 tracks, 2 vias', path.words())
        self.assertTrue(path.complete)

    def test_a_return_through_a_plane_is_measured_up_to_it(self):
        path = layout(geometry(*DIRECT, gnd=PLANE_RETURN)).route('GND', 'C1.2', 'U1.2')
        self.assertEqual(path.planes, ['In1.Cu'])
        self.assertFalse(path.complete)
        self.assertIn('through the GND plane on In1.Cu (one node: not measured inside it)', path.words())

    def test_overlapping_end_caps_are_bridged_not_merged(self):
        # Four tracks whose round ends overlap (KiCad reports contact; no end lies on another's centre line, nothing
        # crosses), the second and third only 0.2 mm long: merging the nearest ends would collapse the chain.
        ends = [((10, 10), (11, 10)), ((11.2, 10.1), (11.4, 10.1)), ((11.6, 10), (11.8, 10)), ((12, 10.1), (14, 10))]
        tracks = [bare(f't{k}', a, b) for k, (a, b) in enumerate(ends)]
        contacts = [['t0', 'u1'], ['t0', 't1'], ['t1', 't2'], ['t2', 't3'], ['t3', 'c1']]
        geo = geometry(tracks, contacts)
        geo['nets']['P']['pads'][1]['at'] = [14_000_000, 10_000_000]
        path = layout(geo).route('P', 'U1.1', 'C1.1')
        pieces = sum(math.dist(a, b) for a, b in ends) + sum(math.dist(ends[k][1], ends[k + 1][0]) for k in range(3))
        self.assertAlmostEqual(path.length_m * 1e3, pieces, places=6)  # 4.073 mm; the merged nodes gave 3.0
        self.assertEqual(sum(w.startswith('join between overlapping') for b in path.branches for w in b.what), 3)
        self.assertIn('(4 tracks)', path.words())

    def test_a_track_over_a_pad_joins_it_where_it_passes(self):
        # U1.1 at (11, 10) sits on a track from (9, 10) to C1.1 at (12, 10): joined at the track's nearer end, the
        # pad would sit on C1.1's node (0 mm); joined where its centre projects onto the track, it is 1 mm away.
        geo = geometry([bare('t1', (9, 10), (12, 10))], [['t1', 'u1'], ['t1', 'c1']])
        geo['nets']['P']['pads'][0]['at'] = [11_000_000, 10_000_000]
        self.assertAlmostEqual(layout(geo).route('P', 'U1.1', 'C1.1').length_m, 1e-3)

    def test_a_track_ending_at_a_pad_edge_is_measured_from_the_pad_centre(self):
        geo = geometry([bare('t1', (10.3, 10), (12, 10))], [['t1', 'u1'], ['t1', 'c1']])
        path = layout(geo).route('P', 'U1.1', 'C1.1')
        self.assertAlmostEqual(path.length_m, 2e-3)  # 0.3 mm of pad copper, 0.8 mm wide, then 1.7 mm of track
        self.assertIn('from the pad centre to a track', ' '.join(w for b in path.branches for w in b.what))

    def test_no_copper_no_path(self):
        self.assertIsNone(layout(geometry(*DIRECT)).route('GND', 'C1.2', 'U1.2'))
        gap = extract.measure(layout(geometry(*DIRECT)), 'GND', 'C1.2', 'U1.2')
        self.assertEqual(gap.status, 'fail')


class Limits(unittest.TestCase):
    def test_a_detour_passes_the_distance_but_fails_path_mm(self):
        rows, measured = judged(geometry(*DETOUR), path_mm=10.0)
        self.assertEqual(rows['path']['status'], 'fail')
        self.assertIn('22.0 mm, limit 10', rows['path']['reason'])
        self.assertEqual(rows['path']['cls'], Hard)
        self.assertEqual(rows['path']['check'], 'routed-path')
        self.assertIn('22.0 mm of copper from U1.1 to C1.1', measured[0]['text'])  # the pads stay 2 mm apart
        rows, _ = judged(geometry(*DIRECT), path_mm=10.0)
        self.assertEqual(rows['path']['status'], 'pass')
        self.assertEqual(rows['path']['evidence']['value'], 2.0)

    def test_a_should_need_is_soft(self):
        rows, _ = judged(geometry(*DETOUR), level='should', path_mm=10.0)
        self.assertEqual(rows['path']['cls'], Soft)

    def test_loop_limits_pass_and_fail(self):
        loop = (bar(2) + bar(2)) * 1e9  # supply and tracked return, 2 mm each, no plane
        rows, _ = judged(geometry(*DIRECT, gnd=TRACKED_RETURN), loop_nh=loop * 1.1)
        self.assertEqual(rows['loop']['status'], 'pass')
        self.assertAlmostEqual(rows['loop']['evidence']['value'], loop)
        self.assertIn('(estimate)', rows['loop']['reason'])
        rows, _ = judged(geometry(*DIRECT, gnd=TRACKED_RETURN), loop_nh=loop * 0.9)
        self.assertEqual(rows['loop']['status'], 'fail')

    def test_a_return_through_a_plane_is_unverified_unless_already_over(self):
        rows, _ = judged(geometry(*DIRECT, gnd=PLANE_RETURN), loop_nh=50.0)
        self.assertEqual(rows['loop']['status'], 'unverified')
        self.assertIn('the copper inside the plane is not measured', rows['loop']['reason'])
        rows, _ = judged(geometry(*DETOUR, gnd=PLANE_RETURN), loop_nh=1.0)
        self.assertEqual(rows['loop']['status'], 'fail')  # the measured part alone is over: the plane only adds
        self.assertIn('at least that much', rows['loop']['reason'])

    def test_a_broken_return_fails(self):
        # No copper joins C1.2 and U1.2: a fact of the saved board (KiCad reports the same open), not a gap in what
        # can be read, so the loop fails rather than staying unverified.
        rows, _ = judged(geometry(*DIRECT), loop_nh=50.0)
        self.assertEqual(rows['loop']['status'], 'fail')
        self.assertIn('no copper of GND joins C1.2 and U1.2', rows['loop']['reason'])

    def test_unreadable_copper_and_a_stackup_without_materials_are_unverified(self):
        unread = extract.Unavailable(Path('x.kicad_pcb'), 'cd' * 32, 'the layout could not be read: no KiCad')
        found = extract.support_paths(design(path_mm=10.0), 'x.kicad_pcb', unread)
        self.assertEqual(found['rows'][0]['status'], 'unverified')
        self.assertIn('no KiCad', found['rows'][0]['reason'])
        self.assertIn('not measured: the layout could not be read', found['measured'][0]['text'])
        rows, _ = judged(geometry(*DIRECT), stack=stack_of(Stackup(4).to_dict()), path_mm=10.0)
        self.assertEqual(rows['path']['status'], 'unverified')
        self.assertIn('Stackup(dielectric_mm=', rows['path']['reason'])

    def test_without_a_limit_only_measurements(self):
        rows, measured = judged(geometry(*DETOUR))
        self.assertEqual(rows, {})
        self.assertEqual(measured[0]['id'], f'{ID}@1')
        self.assertIn('22.0 mm of copper', measured[0]['text'])
        self.assertNotIn('return', measured[0]['paths'])

    def test_a_board_without_impedance_or_analysis_still_reads_its_copper(self):
        """The compiler writes intent['cross_section'] only for boards with impedance or analysis declarations; a
        run measures every board with bound pairs, so the design's own layers must do."""
        d = dict(
            design(),
            layers=[dict(name='F.Cu', copper_thickness_nm=35000), dict(name='B.Cu', copper_thickness_nm=35000)],
        )
        stack = extract.cross_section(d, json.loads(d['intent_json']))
        self.assertEqual(
            (stack['layers'], stack['copper_mm'], stack['dielectric_er']), (['F.Cu', 'B.Cu'], [0.035, 0.035], None)
        )
        self.assertIn('dielectric', extract.stack_problem(stack))
        found = extract.support_paths(d, 'no-such-board.kicad_pcb')  # no layout handed in: read with that stackup
        self.assertEqual(found['rows'], [])
        self.assertIn('not measured', found['measured'][0]['text'])
        stated = dict(layers=['F.Cu'], copper_mm=[0.035], dielectric_mm=[], dielectric_er=None, mask=None)
        self.assertIs(extract.cross_section(d, dict(cross_section=stated)), stated)

    def test_a_provider_on_a_net_joined_through_a_part_is_unverified(self):
        d = design(path_mm=10.0)
        d['nets'].append(dict(name='P2'))
        d['pads'][2]['net'] = 2  # C1.1 on P2, joined to P by a zero-ohm part elsewhere
        found = extract.support_paths(d, 'b', layout(geometry(*DIRECT)))
        self.assertEqual(found['rows'][0]['status'], 'unverified')
        self.assertIn('a path through a part is not measured', found['rows'][0]['reason'])

    def test_an_output_capacitor_beside_its_inductor_is_measured_from_the_inductor(self):
        # The feedback pin U2.3 senses VOUT through a net tie; the capacitor stated beside='lx' is measured where its
        # distance is, from the inductor's pad on VOUT, not through the tie.
        nets = {'U2.2': 'LX', 'U2.3': 'FB', 'U2.4': 'GND', 'L1.1': 'LX', 'L1.2': 'VOUT', 'C4.1': 'VOUT', 'C4.2': 'GND',
                'NT1.1': 'VOUT', 'NT1.2': 'FB'}  # fmt: skip
        lx = dict(id='circuit:support:U2:lx', bound={'U2.2': 'L1'})
        cout = dict(id='circuit:support:U2:cout', ref='U2', what='bypass', to='U2.4', beside='lx')
        found = extract.connections(cout, 'U2.3', 'C4', nets, {lx['id']: lx})
        self.assertEqual(found, dict(supply=('VOUT', 'L1.2', 'C4.1')))
        self.assertEqual(extract.connections(cout, 'U2.3', 'C4', nets)['supply'], ('FB', 'U2.3', None))  # unmeasured


class Declared(unittest.TestCase):
    def board(self, *needs):
        board = FIXTURE.build()
        mcu = FIXTURE.MCU.device
        board.device('U1', Device(mcu.kind, mcu.roles, mcu.props, mcu.evidence).needing(*needs))
        return board

    def test_limits_are_validated(self):
        with self.assertRaisesRegex(DesignError, 'positive'):
            bypass('vdd', to='gnd', farads=(1e-7, None), path_mm=0, source='s')
        with self.assertRaisesRegex(DesignError, 'each=True'):
            bypass('vdd', to='gnd', farads=(1e-7, None), each=False, path_mm=3.0, source='s')
        with self.assertRaisesRegex(DesignError, 'state loop_nh'):
            bypass('vdd', to='gnd', farads=(1e-7, None), returns='gnd', source='s')
        self.assertNotIn('path_mm', bypass('vdd', to='gnd', farads=(1e-7, None), source='s'))  # stored as before
        self.assertEqual(series('lx', 'fb', kind='link', path_mm=3.0, source='s')['path_mm'], 3.0)

    def test_the_return_pad_is_one_pad(self):
        need = bypass('vdd', to='gnd', farads=(8e-8, None), name='vdd', loop_nh=3.0, source='s')
        item = next(i for i in self.board(need).intent['circuit_support'] if i['id'] == ID)
        self.assertEqual(item['returns'], 'U1.3')
        with self.assertRaisesRegex(DesignError, 'loop_nh needs one return pad, vdd has U1.1, U1.2'):
            self.board(bypass('sda', to='gnd', farads=(8e-8, None), loop_nh=3.0, returns='vdd', source='s'))

    def test_bound_pairs_declare_routed_path_requirements(self):
        need = bypass('vdd', to='gnd', farads=(8e-8, None), name='vdd', path_mm=5.0, loop_nh=3.0, level='should',
                      source='s')  # fmt: skip
        board = self.board(need)
        declared = [i for i in support.bind(board, lambda a, b: None) if i.startswith(ID)]
        self.assertEqual(sorted(declared), sorted(f'{ID}@{p}:{s}' for p in '12' for s in ('path', 'loop')))
        found = {r['id']: r for r in board.intent['requirements']}
        self.assertEqual((found[f'{ID}@1:path']['check'], found[f'{ID}@1:path']['cls']), ('routed-path', Soft))
        self.assertNotIn(f'{ID}@1', found)  # no within_mm: no pin proximity
        self.assertIn('back to U1.3 at most 3 nH', found[f'{ID}@1:loop']['text'])


def placeholder_design():
    req = dict(id=f'{ID}@1:path', cls=Hard, text='t', check='routed-path')
    return dict(intent_json=json.dumps(dict(requirements=[req])), components=[])


class Wiring(unittest.TestCase):
    def test_the_kicad_check_alone_leaves_the_row_unverified(self):
        row = requirement_verdicts(placeholder_design(), {}, 'checked-routing-complete')[0]
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('measured after this check by pcbdc run', row['reason'])

    def test_the_run_stage_replaces_the_rows_and_blocks_on_hard_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'bundle'
            bundle.mkdir()
            intent = dict(circuit_support=[dict(id=ID, bound={'U1.1': 'C1'})])
            (bundle / 'design.json').write_text(json.dumps(dict(intent_json=json.dumps(intent))))
            case = flow.Case(flow.Recipe(), {}, None, Path(tmp), 'b', 1, bundle)
            placeholder = dict(id=f'{ID}@1:path', cls=Hard, status='unverified', reason='later', check='routed-path')
            proximity = dict(id=f'{ID}@1', cls=Hard, status='pass', reason='; C1.1 is 1.30 mm from U1.1',
                             check='pin-proximity', evidence=dict(distance_nm=1_300_000))  # fmt: skip
            case.retained = dict(check=dict(raw_report=str(Path(tmp) / 'final.drc.json'),
                                            requirements=[placeholder, proximity], blocking_requirements=[placeholder]))  # fmt: skip
            row = dict(placeholder, status='fail', reason='22.0 mm, limit 10', evidence={})
            note = dict(id=f'{ID}@1', pin='U1.1', provider='C1', text='9.8 mm of copper', paths={})
            with mock.patch.object(extract, 'support_paths', return_value=dict(rows=[row], measured=[note])) as measure:
                flow.measure_support_paths(case)
                flow.measure_support_paths(case)  # a second pass over the same check changes nothing
        self.assertEqual(measure.call_args[0][1].name, 'final.kicad_pcb')
        check = case.retained['check']
        self.assertEqual([r['status'] for r in check['blocking_requirements']], ['fail'])
        found = {r['id']: r for r in check['requirements']}
        self.assertEqual(found[f'{ID}@1']['reason'], '; C1.1 is 1.30 mm from U1.1; 9.8 mm of copper')
        lines = support_copper(dict(support_paths=case.report['support_paths'], retained=case.retained))
        self.assertEqual(lines[0]['text'], f'{ID}@1: 1.3 mm apart, 9.8 mm of copper [path fail]')

    def test_the_stage_runs_only_for_boards_with_bound_pairs(self):
        design = dict(name='b', intent_json=json.dumps(dict(circuit_support=[dict(id=ID, bound={'U1.1': 'C1'})])))
        with mock.patch.object(flow.lowering, 'pair_plan', return_value=([], {}, [])), \
                mock.patch.object(flow.lowering, 'plan_grid_nm', return_value=1), \
                mock.patch.object(flow.lowering, 'layout_strategies', return_value=[]):  # fmt: skip
            self.assertIn('measure_support_paths', flow.stage_plan(flow.Recipe(), design))
            design['intent_json'] = json.dumps({})
            self.assertNotIn('measure_support_paths', flow.stage_plan(flow.Recipe(), design))


if __name__ == '__main__':
    unittest.main()
