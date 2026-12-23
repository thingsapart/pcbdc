# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Explaining a run (pcbdc.diagnose), layout pressure (pcbdc.pressure) and the layout readiness checks
(intent.layout_readiness), on a small hand-made board and a hand-made run directory.

The board: a 16-pad package U1 at (10, 10) with four pads per side (pad 1..4 west, 5..8 south, 9..12 east,
13..16 north), fixed, with a cell (capacitor C2 at a slot, a ground via) east of it; a free capacitor C1 right in
front of the west pads; a free resistor R1 owned by U1 whose window reaches the cell's via; a connector J1 far
east that the west pads' nets go to (so they leave on the wrong side). The run: one seed whose KiCad report has an
open at U1.2 (no copper, a foreign via in front) and one between two stubs; its records say the placement stopped
on its move budget with a failed start, the fan-out trial kept a plan worse than its base, the finish was still
removing opens when its rounds ended. Every failure class the summary names has a case here."""

import json
import tempfile
import unittest
from pathlib import Path

from pcbdc import diagnose
from pcbdc.flow import Recipe, load_recipe, scaled_budgets
from pcbdc.intent import layout_readiness
from pcbdc.pressure import Layout, grid_text, measure

MM = 1_000_000


def box(w, h):
    return [dict(vertices=[dict(x=-w // 2, y=-h // 2), dict(x=w // 2, y=-h // 2), dict(x=w // 2, y=h // 2),
                           dict(x=-w // 2, y=h // 2)])]  # fmt: skip


def pad(component, number, net, x, y, w=300_000, h=800_000):
    return dict(component=component, number=str(number), net=net, local=dict(x=x, y=y), size=dict(x=w, y=h),
                angle_udeg=0, kind='Smd', copper_offset=dict(x=0, y=0))  # fmt: skip


def board(*, track_mm=0.3, window=(2, 9, 3, 11), net_width_mm=0.15, slot_x=3.0):
    """The design dict (as design.json) and its poses (mm): see the module docstring."""
    nets = [dict(name=n, width_nm=round(net_width_mm * MM) if n == 'S2' else 150_000, preferred_width_nm=200_000)
            for n in ['GND', 'S1', 'S2', 'S3', 'S4', 'VDD', 'R']]  # fmt: skip
    pads, comps = [], []

    def part(ref, w, h, domain, pose, plist):
        comps.append(dict(reference=ref, courtyard=box(w, h), domain=domain, first_pad=len(pads), pad_count=len(plist),
                          pose=dict(x=pose[0] * MM, y=pose[1] * MM, angle_udeg=0, bottom=False), module='m'))  # fmt: skip
        pads.extend(pad(len(comps) - 1, *p) for p in plist)

    fixed = lambda x, y: dict(kind='Fixed', points=[dict(x=x * MM, y=y * MM)], rotations_udeg=[0])
    region = lambda x1, y1, x2, y2: dict(kind='Region', points=[dict(x=x1 * MM, y=y1 * MM), dict(x=x2 * MM, y=y2 * MM)],
                                         rotations_udeg=[0])  # fmt: skip
    quad = []
    for k in range(4):  # west, south, east, north; 0.5 mm pitch, centres 1.6 mm out
        for i in range(4):
            along = (i - 1.5) * 500_000
            number = 4 * k + i + 1
            net = [1, 2, 3, 4][i] if k == 0 else 0 if i == 0 else -1
            x, y = [(-1_600_000, along), (along, 1_600_000), (1_600_000, -along), (-along, -1_600_000)][k]
            w, h = (800_000, 300_000) if k in (0, 2) else (300_000, 800_000)
            quad.append((number, net, x, y, w, h))
    part('U1', 4 * MM, 4 * MM, fixed(10, 10), (10, 10), quad)
    part('C1', 1_000_000, 600_000, region(*window), (7.4, 9.75), [(1, 1, -250_000, 0, 300_000, 300_000),
                                                                   (2, 0, 250_000, 0, 300_000, 300_000)])  # fmt: skip
    part('C2', 1_000_000, 600_000, region(0, 0, 30, 20), (10 + slot_x, 10), [(1, 5, -250_000, 0, 300_000, 300_000),
                                                                            (2, 0, 250_000, 0, 300_000, 300_000)])  # fmt: skip
    part('R1', 1_000_000, 600_000, region(13.5, 10.5, 14.5, 11.5), (14, 11), [(1, 6, -250_000, 0, 300_000, 300_000),
                                                                             (2, 0, 250_000, 0, 300_000, 300_000)])  # fmt: skip
    part('J1', 2 * MM, 4 * MM, fixed(26, 10), (26, 10), [(n, net, 0, (n - 2.5) * 600_000, 400_000, 400_000)
                                                         for n, net in zip(range(1, 5), [1, 2, 3, 4])])  # fmt: skip
    cells = [dict(owner='U1', slots={'C2': [round(slot_x * MM), 0, 0]},
                  tracks=[dict(layer='F.Cu', net='VDD', points=[[1_600_000, 250_000], [2_750_000, 0]],
                               width_nm=round(track_mm * MM))],
                  vias=[dict(at=[4_000_000, 1_000_000], diameter_nm=450_000, drill_nm=200_000, net='GND')])]  # fmt: skip
    intent = dict(cells=cells, relative_placement=[])
    design = dict(
        name='diagnose_fixture', components=comps, pads=pads, nets=nets, planes=[dict(net=0)],
        layers=[dict(name='F.Cu', routing=True), dict(name='B.Cu', routing=True)],
        rules=dict(clearance_nm=127_000, track_width_nm=127_000), ownership=[dict(member=3, owner=0)],
        outline=dict(vertices=[dict(x=0, y=0), dict(x=30 * MM, y=0), dict(x=30 * MM, y=20 * MM), dict(x=0, y=20 * MM)]),
        intent_json=json.dumps(intent), cutouts=[],
    )  # fmt: skip
    return design


def scene(design, copper=()):
    """A scene (as views.scene writes it) at the design's poses."""
    poses = [dict(c['pose']) for c in design['components']]
    pads = [dict(x=design['components'][p['component']]['pose']['x'] + p['local']['x'],
                 y=design['components'][p['component']]['pose']['y'] + p['local']['y']) for p in design['pads']]  # fmt: skip
    return dict(poses=poses, pads=pads, copper=list(copper))


def via(net, x, y):
    return dict(x1=round(x * MM), y1=round(y * MM), x2=round(x * MM), y2=round(y * MM), width_nm=450_000,
                drill_nm=200_000, net=net, layers=3)  # fmt: skip


def track(net, a, b):
    return dict(x1=round(a[0] * MM), y1=round(a[1] * MM), x2=round(b[0] * MM), y2=round(b[1] * MM), width_nm=200_000,
                drill_nm=0, net=net, layers=1)  # fmt: skip


# Copper of the routed seed: U1.1 (S1) has an escape stub; a via of S1 stands in front of U1.2 (S2), which has
# none; U1.3 (S3) has a stub and J1.3 a stub that never meet.
COPPER = [track(1, (8.4, 9.25), (7.9, 9.25)), via(1, 7.9, 9.75), track(3, (8.4, 10.25), (7.0, 10.25)),
          track(3, (26, 10.3), (24, 10.3))]  # fmt: skip


def drc():
    end = lambda text, x, y: dict(description=text, pos=dict(x=x, y=y))
    return dict(unconnected_items=[
        dict(items=[end('Pad 2 [S2] of U1 on F.Cu', 8.4, 9.75), end('Pad 2 [S2] of J1 on F.Cu', 26, 9.7)]),
        dict(items=[end('Track [S3] on F.Cu, length 1.4 mm', 7.0, 10.25), end('Track [S3] on F.Cu, length 2 mm', 24, 10.3)]),
    ], violations=[dict(type='track_dangling')])  # fmt: skip


def case_record(directory):
    return dict(
        board='diagnose_fixture', seed=1, round=0, status='checked-partial', opens=2, case_wall_s=120,
        bundle=str(directory / 'bundles' / 'diagnose_fixture'), cell_slots_off=[['U1', 'C2', 0.7]],
        cell_copper=dict(status='polished', authored=1, authored_refused=1), engine_options=dict(pairs='', cells='x'),
        placement=dict(status='native-legalized', poses_tested=1000, geometry_rejections=800, elapsed_s=50,
                       joint=dict(starts=[dict(start=0, legal=False, failure='no-legal-pose-found-in-sampled-domain:C1'),
                                          dict(start=1, legal=True, failure='')],
                                  anneal=dict(moves=3_000_000, move_budget=3_000_000, seconds=30, budget_s=60,
                                              time_fallback_hit=False, stalled_early_stop=False),
                                  cells=dict(refusals=['C2 @ U1: courtyard or reserve of C1']))),
        placement_s=50,
        fanout_trial=dict(base=dict(conflicts=2, unplanned=0), all=dict(conflicts=9, unplanned=0, kept=True),
                          sides=[dict(component='U1', side='-x')], seconds=20, fallback=dict(plans=0, untested_sides=0)),
        iterations=[dict(stage='fresh-source-finish', native=dict(termination='completed-bounded-pass', elapsed_s=30),
                         operation=dict(native_call_s=30, budget=dict(expansions=2_000_000, seconds=120),
                                        global_report=dict(termination='plateau', iterations_completed=50),
                                        rounds=[dict(signal_unresolved_before=6, signal_unresolved_after=4),
                                                dict(signal_unresolved_before=4, signal_unresolved_after=2)]))],
        timing=dict(total=120),
    )  # fmt: skip


def json_pad(design, ref, number):
    refs = [c['reference'] for c in design['components']]
    return next(i for i, p in enumerate(design['pads']) if refs[p['component']] == ref and p['number'] == number)


def run_directory(root):
    """A run directory as `pcbdc run` leaves it, with one seed."""
    design = board()
    (root / 'bundles' / 'diagnose_fixture').mkdir(parents=True)
    (root / 'bundles' / 'diagnose_fixture' / 'design.json').write_text(json.dumps(design))
    seed = root / 'diagnose_fixture' / 'seed-1'
    (seed / 'final').mkdir(parents=True)
    (seed / 'final' / 'b-0043-final-kicad.drc.json').write_text(json.dumps(drc()))
    (seed / 'final' / 'b-unresolved-0043.scene.json').write_text(json.dumps(scene(design, COPPER)))
    record = case_record(root)
    # A failing distance row between two free parts, and the finish plan with one connection it left unplanned.
    record['retained'] = dict(
        check=dict(
            blocking_requirements=[
                dict(
                    check='decouple',
                    id='decouple:C1',
                    evidence=dict(a='C1.1', b='R1.1', distance_nm=4_200_000, maximum_nm=3_000_000),
                )
            ]
        )
    )
    (seed / 'finish').mkdir()
    (seed / 'finish' / 'plan-summary.json').write_text(
        json.dumps(dict(connections=[dict(net=2, a=1, b=json_pad(design, 'J1', '2'), outcome='grid-access-deficit')]))
    )
    (seed / 'case.json').write_text(json.dumps(record))
    (root / 'report.json').write_text(json.dumps(dict(options={}, hard_width_nets=['S4'])))
    return root


class Corridor(unittest.TestCase):
    """Class 1: what stands in front of a pad, nearest first, with its kind and distance."""

    def test_a_stuck_pad_names_the_via_and_the_free_part_in_front(self):
        layout = Layout.from_records(board(), scene(board(), COPPER))
        u1_2 = 1
        self.assertEqual(layout.side(u1_2)[0], 'W')
        self.assertEqual(layout.pad_copper(u1_2), 0)
        front = layout.corridor(u1_2)
        self.assertEqual((front[0]['what'], front[0]['net'], front[0]['out']), ('via', 'S1', 0.5))
        parts = [r for r in front if r['what'] == 'part']
        self.assertEqual((parts[0]['name'], parts[0]['kind']), ('C1', 'free'))

    def test_a_pad_with_its_stub_has_copper(self):
        layout = Layout.from_records(board(), scene(board(), COPPER))
        self.assertGreater(layout.pad_copper(0), 0)


class Readiness(unittest.TestCase):
    """Classes 3, 4, 6 and 9 decided from the compiled design alone (class 5, parts on a cell's copper, is now
    refused by the placer: tests/test_cell_lanes.py)."""

    def checks(self, design):
        return {(r['check'], r['severity']) for r in layout_readiness(design)}

    def test_a_clean_board_has_no_error(self):
        self.assertFalse([r for r in layout_readiness(board(window=(2, 2, 28, 18))) if r['severity'] == 'error'])

    def test_cell_track_narrower_than_its_net_is_an_error(self):
        design = board(track_mm=0.1)
        self.assertIn(('cell-copper', 'error'), self.checks(design))

    def test_a_net_wider_than_its_pad_is_a_warning(self):
        found = [r for r in layout_readiness(board(net_width_mm=0.35)) if r['check'] == 'net-width']
        self.assertEqual(len(found), 1)
        self.assertIn('S2', found[0]['text'])

    def test_a_slot_touching_its_owner_is_a_note(self):
        # U1's courtyard ends at 2 mm, C2's at slot_x - 0.5: touching at slot_x = 2.5.
        self.assertIn(('cell-slot', 'note'), self.checks(board(slot_x=2.5)))
        self.assertNotIn(('cell-slot', 'note'), self.checks(board(slot_x=3.0)))

    def test_an_over_full_window_is_an_error(self):
        design = board()
        for k in range(12):  # twelve more parts held in C1's small window
            design['components'].append(dict(design['components'][1], reference=f'X{k}', first_pad=0, pad_count=0))
        self.assertIn(('window-fill', 'error'), self.checks(design))


class Pressure(unittest.TestCase):
    """Classes 7 and 8 after placement: wrong-side pads, blocked pads, stretched local nets, grids."""

    def test_measures(self):
        layout = Layout.from_records(board(), scene(board(), COPPER))
        found = measure(layout, [(8.4, 9.75)])
        west = [s for s in found['sides'] if s['part'] == 'U1' and s['side'] == 'W'][0]
        self.assertEqual(west['wrong'], 3)  # their nets go only to J1, east of U1; S1 also to C1, in front
        self.assertGreaterEqual(west['blocked'], 1)  # C1 in front
        self.assertEqual([g['columns'] for g in found['grids']], [4, 4])  # 30 x 20 mm: 4 x 2, then 4 x 4
        self.assertEqual(sum(c['opens'] for c in found['grids'][0]['cells']), 1)
        self.assertEqual(len(grid_text(found['grids'][0], 'fill', extra='opens')), 3)

    def test_cell_copper_blockers_are_rebuilt_from_the_poses(self):
        design = board()
        design['components'][3]['pose'].update(x=14 * MM, y=11 * MM)  # R1 on the cell's via at (14, 11)
        layout = Layout.from_records(design, scene(design))
        found = diagnose.cell_copper_blockers(layout)
        self.assertEqual([(r['part'], r['kind']) for r in found], [('R1', 'owned')])


class Summary(unittest.TestCase):
    """The whole summary of a run directory: opens, limits, couplings, actions, files and limits of length."""

    def test_summary_of_a_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_directory(Path(tmp))
            found = diagnose.summarise(run)
            lines = diagnose.write(found)
            b = found['boards']['diagnose_fixture']
            self.assertTrue(lines[0].startswith('Status: Partial | Stage: Fan-out | Next: '))
            self.assertTrue(lines[0].endswith('| Goal: Zero opens'))
            stuck = [g for g in b['recurring'] if g['pad'] == 'U1.2'][0]
            self.assertEqual((stuck['left'], stuck['side']), ('fan-out', 'W'))
            self.assertEqual(stuck['front'][0]['what'], 'via')
            self.assertTrue(stuck['wrong'])  # S2 goes to J1, east; U1.2 faces west
            self.assertIn('unplanned (grid-access-deficit)', stuck['why'])
            fails = b['seeds'][0]['distance_fails']
            self.assertTrue(fails[0]['loose'])
            stubs = [g for g in b['recurring'] if g['net'] == 'S3'][0]
            self.assertIn('stubs unjoined', stubs['why'])
            stages = {s['stage']: s for s in b['seeds'][0]['stages']}
            self.assertEqual(stages['placement']['stopped'], 'work')
            self.assertFalse(stages['placement']['more_helps'])
            self.assertIn('no legal pose', stages['placement']['cause'])
            self.assertTrue(stages['fan-out trial']['worse_kept'])
            self.assertTrue(stages['finish']['more_helps'])
            self.assertIn('--negotiated-rounds', stages['finish']['knob'])
            self.assertEqual(b['blockers'][0]['part'], 'C1')
            self.assertTrue(any('S4' in c for c in b['couplings']))
            kinds = [a['kind'] for a in b['actions']]
            self.assertIn('auto', kinds)
            self.assertIn('source', kinds)
            text = (run / 'summary.md').read_text().splitlines()
            self.assertLessEqual(len(text), diagnose.LIMITS['total_lines'] + 3)
            self.assertTrue((run / 'summary.json').exists())

    def test_zero_opens_with_a_failing_hard_row_is_not_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_directory(Path(tmp))
            path = run / 'diagnose_fixture' / 'seed-1' / 'case.json'
            record = json.loads(path.read_text())
            record['opens'] = 0
            (path.parent / 'final' / 'b-0043-final-kicad.drc.json').write_text(json.dumps(dict(unconnected_items=[])))
            path.write_text(json.dumps(record))
            lines = diagnose.write(diagnose.summarise(run))
            self.assertTrue(lines[0].startswith('Status: Blocked | Stage: Check'))
            self.assertIn('HARD ROWS NOT PASSING 1', lines[1])
            self.assertIn('Hard requirements not passing', (run / 'summary.md').read_text())

    def test_engine_options_that_differ_between_seeds_are_a_coupling(self):
        cases = [dict(engine_options=dict(pairs='')), dict(engine_options=dict(pairs='', pair_split_off='1'))]
        self.assertIn('pair_split_off', diagnose.couplings(cases, dict(report={}), None)[0])

    def test_the_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_directory(Path(tmp))
            self.assertEqual(diagnose.main([str(run)]), 0)
            self.assertTrue((run / 'summary.md').read_text().startswith('# Run summary'))

    def test_escape_feedback_finds_only_movable_blockers(self):
        layout = Layout.from_records(board(), scene(board(), COPPER))
        found = diagnose.movable_blockers(layout, drc())
        self.assertEqual([(r['part'], r['pads']) for r in found], [('C1', ['U1.2'])])


class BudgetScale(unittest.TestCase):
    """The one knob for stage allotments."""

    def test_scaling(self):
        recipe = load_recipe('dense', dict(budget_scale={'finish': 2, 'global': 0.5, 'fanout_trial': 1.5}))
        scaled = scaled_budgets(recipe)
        self.assertEqual((scaled.finish_seconds, scaled.finish_expansions), (240.0, 4_000_000))
        self.assertEqual((scaled.global_seconds, scaled.global_iterations), (60.0, 30))
        self.assertEqual(scaled.fanout_trial_seconds, 180.0)

    def test_unknown_stage_or_bad_factor(self):
        for bad in ({'routing': 2}, {'finish': 0}, {'finish': 'x'}):
            with self.assertRaises(ValueError):
                load_recipe('small', dict(budget_scale=bad))

    def test_default_changes_nothing(self):
        recipe = load_recipe('dense')
        self.assertEqual(recipe.budget_scale, {})
        self.assertEqual(scaled_budgets(recipe), recipe)
        self.assertEqual(Recipe().escape_feedback, 0)


if __name__ == '__main__':
    unittest.main()
