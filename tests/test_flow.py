# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The run (pcbdc/flow.py) and what it derives from the design (pcbdc/lowering.py): recipes and their flags, the
stage table, report lines, design-derived engine inputs and the declared-link width policy."""

import argparse
import io
import json
import math
import os
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path
from unittest import mock
from types import SimpleNamespace as Pose

from pcbdc import engine, flow, lowering, stages


def design(**intent):
    components = [dict(reference='U1', first_pad=0, pad_count=1), dict(reference='C1', first_pad=1, pad_count=1)]
    pads = [dict(component=0, number='1', net=0), dict(component=1, number='1', net=0)]
    return dict(components=components, pads=pads, nets=[dict(name='N')], rules={}, intent_json=json.dumps(intent))


class DesignInputs(unittest.TestCase):
    def setUp(self):
        self.saved = engine.options.snapshot()

    def tearDown(self):
        engine.options.restore(self.saved)

    def test_link_width_steps(self):
        engine.options.set(hard_width_floor_pct=None)
        self.assertEqual(lowering.link_width_steps(), [None])  # no hard widths: the router's ordinary rules
        for floor, steps in ((100, [100]), (90, [100, 90]), (80, [100, 80]), (50, [100, 80]), (10, [100, 80])):
            engine.options.set(hard_width_floor_pct=floor)
            self.assertEqual(lowering.link_width_steps(), steps, floor)  # full width first, never under 80 %
        self.assertEqual(lowering.LINK_WIDTH_MIN_PCT, 80)

    def test_placement_options(self):
        d = design(
            cells=[dict(owner='U1', slots={'C1': [1000, -2000, 90]})],
            relative_placement=[dict(a='U1', b='C1', dx_nm=[-5, 5], dy_nm=None)],
        )
        self.assertEqual(
            lowering.placement_options(d),
            dict(cells='U1|C1|1000|-2000|90', relative='U1|C1|-5|5|-1000000000000|1000000000000'),
        )
        self.assertEqual(lowering.placement_options(design()), dict(cells='', relative=''))

    def test_an_incomplete_placement_always_says_why(self):
        """The placer clears its failure when the final legality check refuses a pose after annealing: the reason
        printed is then built from its report and the poses it left, never empty."""
        f = lowering.placement_failure
        self.assertEqual(f(dict(status='placement-incomplete', failure='fixed-anchor-conflict:J1')),
                         'fixed-anchor-conflict:J1')  # fmt: skip
        starts = [dict(start=0, legal=False, failure='no-legal-pose-found-in-sampled-domain:U3'),
                  dict(start=1, legal=False, failure='')]  # fmt: skip
        self.assertEqual(f(dict(status='placement-incomplete', failure='', joint=dict(starts=starts))),
                         'no start was legalized: no-legal-pose-found-in-sampled-domain:U3')  # fmt: skip
        annealed = dict(status='placement-incomplete', failure='', placed_components=2, components=2,
                        joint=dict(starts=[dict(start=0, legal=True, failure='')]))  # fmt: skip
        square = lambda h: [dict(vertices=[dict(x=-h, y=-h), dict(x=h, y=-h), dict(x=h, y=h), dict(x=-h, y=h)])]
        d = design()
        for c in d['components']:
            c['courtyard'] = square(1_000_000)
        d['outline'] = dict(vertices=[dict(x=0, y=0), dict(x=10_000_000, y=0), dict(x=10_000_000, y=10_000_000),
                                      dict(x=0, y=10_000_000)])  # fmt: skip
        poses = [Pose(x=5_000_000, y=5_000_000, angle_udeg=0, bottom=0),
                 Pose(x=6_500_000, y=5_000_000, angle_udeg=0, bottom=0)]  # fmt: skip
        said = f(annealed, d, poses)
        self.assertIn('the final legality check refused a pose (2 of 2 parts placed)', said)
        self.assertIn('U1 and C1 overlap by 0.50 mm', said)
        self.assertTrue(f(dict(status='placement-incomplete')))

    def test_a_cell_refusal_names_its_obstacle(self):
        """The placer's generic 'board edge, cutout, exclusion or pad clearance' becomes what the placed board
        shows: the edge and how far, or the keep-out with its reason and how deep."""
        square = lambda x1, y1, x2, y2: dict(vertices=[dict(x=x1, y=y1), dict(x=x2, y=y1), dict(x=x2, y=y2),
                                                       dict(x=x1, y=y2)])  # fmt: skip
        d = design(cells=[dict(owner='U1', slots={'C1': [3_000_000, 0, 0]})])
        for c in d['components']:
            c['courtyard'] = [square(-500_000, -500_000, 500_000, 500_000)]
        d.update(outline=square(0, 0, 20_000_000, 20_000_000), cutouts=[],
                 exclusions=[dict(kind='component', anchor=0, reason='antenna clearance',
                                  polygon=square(2_800_000, -1_000_000, 4_000_000, 1_000_000))])  # fmt: skip
        generic = 'C1 @ U1: ' + lowering.GENERIC_BLOCKER
        inside = Pose(x=10_000_000, y=10_000_000, angle_udeg=0)
        said = lowering.explain_refusals(d, [inside, inside], [generic, 'C1 @ U1: courtyard or reserve of U2'])
        self.assertEqual(said[0], 'C1 @ U1: it lies 0.70 mm inside the part keep-out "antenna clearance" '
                                  '(anchored to its owner)')  # fmt: skip
        self.assertEqual(said[1], 'C1 @ U1: courtyard or reserve of U2')  # already specific
        d['exclusions'] = []
        edge = Pose(x=17_000_000, y=10_000_000, angle_udeg=0)
        self.assertEqual(lowering.explain_refusals(d, [edge, edge], [generic]),
                         ['C1 @ U1: its courtyard at the slot leaves the board by 0.50 mm'])  # fmt: skip
        self.assertIn('pad clearance, or the keep-out of a part placed after it',
                      lowering.explain_refusals(d, [inside, inside], [generic])[0])  # fmt: skip

    def test_a_distance_limit_is_held_inside_the_circle_the_check_measures(self):
        """The engine holds a window per axis, the saved board measures a radius: the window is the square inside
        the circle (half-side limit / sqrt 2), intersected with the author's own windows."""
        reach = 3_000_000
        d = design(relative_placement=[dict(a='U1', b='C1', dx_nm=None, dy_nm=None, max_distance_nm=reach),
                                       dict(a='U1', b='C2', dx_nm=[-5_000_000, 1_000_000], dy_nm=None,
                                            max_distance_nm=reach)])  # fmt: skip
        half = math.floor(reach / math.sqrt(2))
        self.assertEqual(lowering.placement_options(d)['relative'],
                         f'U1|C1|{-half}|{half}|{-half}|{half};U1|C2|{-half}|1000000|{-half}|{half}')  # fmt: skip
        self.assertLessEqual(math.hypot(half, half), reach)  # every corner passes the radius check
        from pcbdc.check import measured

        said = measured(dict(a='U1', b='C1', offset_nm=[2e6, 2e6], distance_nm=2.83e6, max_distance_nm=reach,
                             dx_nm=None, dy_nm=None))  # fmt: skip
        self.assertIn('2.83 mm apart (limit 3.00 mm, a radius; the placer holds dx -2.12..2.12 and dy', said)

    def test_cells_on_a_placed_board(self):
        d = design(
            cells=[
                dict(
                    owner='U1',
                    slots={'C1': [2_000_000, 0, 0]},
                    exits=['C1.1'],
                    tracks=[dict(net='N', layer='F.Cu', width_nm=200_000, points=[[0, 0], [2_000_000, 0]])],
                    vias=[dict(net='N', at=[0, 1_000_000], diameter_nm=600_000, drill_nm=300_000)],
                )
            ]
        )
        # owner turned by 270 degrees: its +x points to board +y
        poses = [
            Pose(x=10_000_000, y=10_000_000, angle_udeg=270_000_000),
            Pose(x=10_000_000, y=12_000_000, angle_udeg=270_000_000),
        ]
        self.assertEqual(lowering.cell_slots(d, poses), [])
        self.assertEqual(
            lowering.cell_copper(d, poses),
            'N|F.Cu|200000|10000000|10000000|10000000|12000000;N|via|600000|9000000|10000000|300000',
        )
        poses[1] = Pose(x=10_000_000, y=15_000_000, angle_udeg=0)
        self.assertEqual(lowering.cell_slots(d, poses), [('U1', 'C1', 3.0)])
        self.assertEqual(lowering.cell_exits(d, [Pose(x=1, y=2), Pose(x=3, y=4)]), 'N|3|4')

    def test_hard_width_options(self):
        options, names = lowering.hard_width_options(
            design(power_widths=[dict(net='B'), dict(net='A'), dict(net='A')]), 50
        )
        self.assertEqual(
            (options, names), (dict(plan_power_widths=2, hard_width_nets='A,B', hard_width_floor_pct=50), ['A', 'B'])
        )

    def test_net_vias_count_converter_output(self):
        # A boost output star: each wire branch is under the 1 A row, the converter feeds 1.1 A into the net.
        from unittest import mock

        nets = ['VIN', 'VOUT']
        refs = ['U', 'L1', 'L2']
        pins = [('U', 'IN', 0), ('U', 'OUT', 1), ('L1', '1', 1), ('L2', '1', 1)]
        d = dict(
            components=[dict(reference=r) for r in refs],
            nets=[dict(name=n) for n in nets],
            pads=[dict(component=refs.index(r), number=p, net=n) for r, p, n in pins],
            intent_json=json.dumps(
                dict(via_current_table=dict(rows=[dict(from_a=1.0, drill_nm=400_000, diameter_nm=800_000)]))
            ),
        )
        load = lambda a: {'m': dict(peak_a=a, continuous_a=a)}
        tree = dict(
            nominal_v=5.0,
            nodes=[
                dict(id='s', kind='source', capacity_a=9, pin=dict(ref='U', pin='IN')),
                dict(id='o', kind='junction', pin=dict(ref='U', pin='OUT')),
                dict(id='a', kind='load', loads=load(0.55), pin=dict(ref='L1', pin='1')),
                dict(id='b', kind='load', loads=load(0.55), pin=dict(ref='L2', pin='1')),
            ],
            branches=[
                dict(**{'from': 's'}, to='o', kind='converter', efficiency=1.0, input_v=5.0, output_v=5.0),
                dict(**{'from': 'o'}, to='a'),
                dict(**{'from': 'o'}, to='b'),
            ],
        )
        with mock.patch('pcbdc.physical.power_forests', return_value=((None, dict(trees={'t': tree})), None)):
            self.assertEqual(lowering.net_vias(d), [('VOUT', 800_000, 400_000, 1.1)])


def run_design(**intent):
    """A small compiled design for the stage plan: one part, one pad, the given intent."""
    return dict(
        name='demo',
        components=[dict(reference='U1', first_pad=0, pad_count=1)],
        pads=[dict(component=0, number='1', net=0, local=dict(x=0, y=0))],
        nets=[dict(name='N', width_nm=150_000, preferred_width_nm=0)],
        intent_json=json.dumps(intent),
    )


class Recipes(unittest.TestCase):
    def test_every_option_has_a_meaning_and_valid_default(self):
        for f in fields(flow.Recipe):
            self.assertTrue(f.metadata['meaning'], f.name)
            self.assertIn(f.metadata['kind'], ('bool', 'int', 'float', 'str', 'dict'), f.name)
        flow.Recipe().check()
        self.assertIn('joint_placement', flow.OPTION_GROUPS)

    def test_built_in_recipes(self):
        small = flow.load_recipe('small', project=None)
        self.assertEqual(flow.load_recipe(project=None), small)  # the default recipe
        self.assertEqual((small.workers, small.repair_trials, small.finish_seconds), (4, 256, 240.0))
        self.assertEqual((small.probe, small.checked_links, small.ffc_entry, small.polish), (False, False, False, True))
        dense = flow.load_recipe('dense', project=None)
        self.assertEqual((dense.repair_trials, dense.finish_seconds, dense.ffc_entry), (128, 120.0, True))
        self.assertTrue(dense.pin_swaps and dense.critical_first and dense.co_route_power)  # pin_swaps from small
        self.assertEqual((dense.bin_target, dense.hard_power_width, dense.route_demand), (0.6, 50, 3000.0))

    def test_overrides_and_checks(self):
        recipe = flow.load_recipe('dense', dict(finish_seconds=180, engine_options=dict(a='1')), project=None)
        self.assertEqual((recipe.finish_seconds, recipe.engine_options), (180.0, dict(a='1')))
        with self.assertRaisesRegex(ValueError, 'Unknown recipe option'):
            flow.make_recipe(dict(finish_secs=1))
        with self.assertRaisesRegex(ValueError, 'expected int'):
            flow.make_recipe(dict(workers='4'))
        with self.assertRaisesRegex(ValueError, 'outside'):
            flow.make_recipe(dict(workers=9))
        with self.assertRaisesRegex(ValueError, 'not one of'):
            flow.make_recipe(dict(router='maze'))
        with self.assertRaisesRegex(ValueError, 'co_route_power'):
            flow.make_recipe(dict(co_route_power=True, power_skeleton=True))

    def test_project_recipes_from_pcbdc_toml(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'boards').mkdir()
            (root / 'pcbdc.toml').write_text(
                '[project]\nboards = "boards"\n'
                '[recipe.tight]\nextends = "dense"\nfinish_seconds = 300\n'
                '[recipe.tighter]\nextends = "tight"\nrepair-trials = 512\n'
                '[recipe.loop]\nextends = "loop"\n'
            )
            recipe = flow.load_recipe('tighter', project=root)
            self.assertEqual((recipe.finish_seconds, recipe.repair_trials, recipe.critical_first), (300.0, 512, True))
            with self.assertRaisesRegex(ValueError, 'loops'):
                flow.load_recipe('loop', project=root)
            with self.assertRaisesRegex(ValueError, 'Unknown recipe'):
                flow.load_recipe('missing', project=root)
            (root / 'pcbdc.toml').write_text('[project]\nboards = "boards"\n[recipe.dense]\nworkers = 1\n')
            with self.assertRaisesRegex(ValueError, 'built-in'):
                flow.load_recipe('dense', project=root)

    def test_flags_are_generated_from_the_table(self):
        parser = argparse.ArgumentParser()
        flow.recipe_flags(parser)
        args = parser.parse_args(
            ['--finish-seconds', '180', '--no-polish', '--engine-option', 'PCBDC_MAZE_LABELS=9',
             '--build-arg', 'modules={"U1": [1, 2, 0]}', '--build-arg', 'variant=b', '--router', 'guided']
        )  # fmt: skip
        self.assertEqual(
            flow.recipe_overrides(args),
            dict(
                finish_seconds=180.0,
                polish=False,
                engine_options=dict(maze_labels='9'),
                build_args=dict(modules={'U1': [1, 2, 0]}, variant='b'),
                router='guided',
            ),
        )
        self.assertEqual(flow.recipe_overrides(parser.parse_args([])), {})  # an absent flag keeps the recipe
        flags = {a.dest for a in parser._actions}
        self.assertTrue({f.name for f in fields(flow.Recipe)} <= flags)

    def test_policy_and_engine_settings_of_the_small_recipe(self):
        small = flow.load_recipe('small', project=None)
        policy = flow.run_policy(small)
        self.assertEqual(
            policy['global'],
            dict(grid_nm=200000, seconds=120, expansions=100000000, connection_expansions=1000000, iterations=60),
        )
        self.assertEqual(
            policy['finish'],
            dict(seconds=240.0, expansions=2000000, predicates=20000000, grid_nm=100000, repair_trials=256),
        )
        self.assertEqual((policy['negotiated_rounds'], policy['copper_cleanup']), (3, 'boundaries'))
        self.assertEqual(policy['probe'], flow.BUDGETS['probe'])
        self.assertEqual(
            flow.engine_settings(flow.load_recipe('small', dict(rails='legacy'), project=None)),
            dict(polish='1', passive_levers='1', cluster_placement='1', cluster_gap_um='600'),
        )
        self.assertEqual(flow.engine_settings(flow.load_recipe('dense', project=None))['plan_power_widths'], '2')
        guided = flow.make_recipe(dict(router='guided', global_seconds=45))
        self.assertEqual(flow.run_policy(guided)['global']['seconds'], 45)
        self.assertNotIn('negotiated_rounds', flow.run_policy(guided))


class StageTable(unittest.TestCase):
    def test_stage_plan_of_the_built_in_recipes(self):
        small = flow.load_recipe('small', project=None)
        dense = flow.load_recipe('dense', project=None)
        tail = ['fan_out', 'route_and_repair', 'review_with_kicad', 'publish']
        head = ['open_board', 'place', 'lay_cells', 'review_placement']
        self.assertEqual(flow.stage_plan(small, run_design()), head[:3] + ['refine_rail_placement'] + head[3:] + tail)
        legacy = flow.load_recipe('small', dict(rails='legacy'), project=None)
        self.assertEqual(flow.stage_plan(legacy, run_design()), head + tail)
        self.assertEqual(flow.stage_plan(dense, run_design()), head + ['check_cable_entry'] + tail)
        pairs = run_design(diff_pairs=[dict(a='N', b='N', gap_nm=1, max_uncoupled_nm=1, max_skew_nm=1)])
        self.assertIn('route_critical_nets', flow.stage_plan(dense, pairs))
        self.assertNotIn('route_pair_ends', flow.stage_plan(dense, pairs))  # critical-first splits pairs itself
        paired = flow.make_recipe(dict(pairs=True))
        self.assertIn('route_pair_ends', flow.stage_plan(paired, pairs))
        linked = flow.stage_plan(small, run_design(links=[dict(id='L', a='U1.1', b='U1.1', layer='F.Cu')]))
        self.assertIn('route_links', linked)
        classic = flow.make_recipe(dict(router='guided', kicad_check='all', fanout_first='off', checked_links=True))
        self.assertEqual(
            flow.stage_plan(classic, run_design()),
            head + ['check_cable_entry', 'reserve_access', 'route_and_repair', 'repair_checked_links', 'publish'],
        )
        names = [stage.__name__ for stage, _ in flow.stages()]
        self.assertEqual(len(names), len(set(names)))
        for stage, _ in flow.stages():
            self.assertTrue(stage.__doc__, stage.__name__)


class Reports(unittest.TestCase):
    def test_summary_lines(self):
        def case(board, seed, opens, requirements=(), warnings=0, minutes=0.5):
            check = dict(missing_connection_records=opens, physical_errors=0, warnings=warnings,
                         requirements=list(requirements))  # fmt: skip
            return dict(board=board, seed=seed, retained=dict(check=check), campaign_case_s=minutes * 60)

        red, yellow, plain = '\033[31m', '\033[33m', '\033[0m'
        hard = [dict(id='routing-complete', cls='hard', status='fail'), dict(id='part:U1', cls='hard', status='fail'),
                dict(id='part:U2', cls='hard', status='fail'), dict(id='rel:a', cls='soft', status='fail')]  # fmt: skip
        cases = [
            case('b', 2, 1, hard, warnings=3),
            case('a', 1, 0),
            dict(board='b', seed=1, error=dict(message='boom')),
        ]
        lines = stages.summary_lines(cases, color=True)
        self.assertEqual(lines[0], 'a s1: 0 opens | 0.5 min')
        self.assertEqual(lines[1], f'b s1: {red}failed{plain} boom')
        self.assertEqual(
            lines[2], f'b s2: {red}1 opens{plain} | {red}part{plain} | {yellow}relation 3 DRC warnings{plain} | 0.5 min'
        )
        plain_lines = stages.summary_lines(cases)
        self.assertEqual(plain_lines[2], 'b s2: 1 opens | part | relation 3 DRC warnings | 0.5 min')
        self.assertNotIn('\033', ''.join(plain_lines))

    def test_colour_only_on_a_terminal_without_no_color(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        with mock.patch.dict(os.environ, {'TERM': 'xterm'}):
            os.environ.pop('NO_COLOR', None)
            self.assertTrue(stages.use_color(Terminal()))
            self.assertFalse(stages.use_color(io.StringIO()))
            os.environ['NO_COLOR'] = '1'
            self.assertFalse(stages.use_color(Terminal()))

    def test_timing_and_placement_table(self):
        timing = stages.case_timing(dict(placement_s=30, case_wall_s=120, fanout_trial=dict(seconds=30)))
        self.assertEqual(timing['route_and_checks'], 60)
        self.assertEqual(
            stages.timing_text(timing),
            '2.0 min = place 0.5 + links 0.0 + critical 0.0 + fanout trial 0.5 + route and checks 1.0',
        )
        rows = [dict(seed=s, status='native-legalized', failure='', clusters=None,
                     rows=[('decouple:U1.1', d, 2.0, d <= 2.0)]) for s, d in ((1, 1.5), (2, 2.5))]  # fmt: skip
        table = flow.placement_table(rows)
        self.assertEqual(table[1], 'decouple:U1.1                  2.0  1.50   2.50*  1/2')
        self.assertEqual(table[2], 'seed 1 native-legalized  clusters')


class Lowering(unittest.TestCase):
    def test_plan_grid_and_fine_pitch_pads(self):
        pads = [dict(component=0, number=str(i), net=0 if i else -1, local=dict(x=i * 400_000, y=0)) for i in range(20)]
        d = dict(components=[dict(reference='U1', first_pad=0, pad_count=20)], pads=pads,
                 nets=[dict(name='N', preferred_width_nm=0)], intent_json='{}')  # fmt: skip
        self.assertEqual(lowering.plan_grid_nm('auto', d), 50_000)
        self.assertEqual(lowering.plan_grid_nm('200', d), 200_000)
        self.assertEqual(lowering.fine_pitch_pads(d), list(range(1, 20)))  # unconnected pad 0 left out
        self.assertEqual(lowering.fine_pitch_pads(d, max_pads=16), [])
        d['nets'][0]['preferred_width_nm'] = 600_000  # a power net is not escaped through a via
        self.assertEqual(lowering.fine_pitch_pads(d), [])
        sides = lowering.pad_sides(d, [0, 5])
        self.assertEqual(sides, {(0, 'centre'): [0], (0, '+x'): [5]})

    def test_pair_plan(self):
        pair = dict(a='A', b='B', gap_nm=100_000, max_uncoupled_nm=2_000_000, max_skew_nm=500_000)
        d = dict(components=[dict(reference='U1'), dict(reference='J1', fanout=dict(rings=1))],
                 nets=[dict(name='A', width_nm=200_000), dict(name='B', width_nm=200_000), dict(name='R', width_nm=1),
                       dict(name='F', width_nm=1)],
                 pads=[dict(component=1, net=3)],
                 intent_json=json.dumps(dict(diff_pairs=[pair],
                                             reference_continuity=[dict(nets=['A', 'R', 'F', 'R'])])))  # fmt: skip
        self.assertEqual(lowering.pair_plan(d, pairs=False, critical_first=False), ([], {'A': (2.0, 0.5)}, []))
        split, limits, singles = lowering.pair_plan(d, pairs=False, critical_first=True)
        self.assertEqual((split, singles), ([('A', 'B', 200_000, 100_000)], ['R']))  # F waits for its fanout

    def test_scoped_rounds_and_power_boosts(self):
        d = run_design(layout_strategies=[dict(kind='power-feedback', parts=['U1'], params=dict(rounds=2))])
        self.assertEqual(lowering.scoped_rounds(d, 'power-feedback', 'rounds', 0), (2, {0}, set()))
        self.assertEqual(lowering.scoped_rounds(d, 'power-feedback', 'rounds', 3), (3, None, None))
        d = dict(components=[dict(reference='U1'), dict(reference='C1')],
                 pads=[dict(component=0, number='1'), dict(component=1, number='1')])  # fmt: skip
        branches = [dict(branch='U1.1->C1.1', status='ok', drop_bound_v=0.1)]
        check = dict(connectivity=dict(power=dict(cases=[dict(branches=branches)])))
        self.assertEqual(lowering.power_boosts(d, check), [(0, 1, 2.0)])
        self.assertEqual(lowering.power_boosts(d, check, [(0, 1, 2.0)]), [(0, 1, 4.0)])


def rail_design():
    """A 1 mm rail P (root J1.1 at 1 A) feeding U1.1 (0.9 A), a pull-up R1.1 (no stated current, declared a
    resistor), an LED resistor R2.1 (0.02 A stated), a capacitor C1.1 (no current, not a resistor) and a signal
    net S on R1.2."""
    refs = ['J1', 'U1', 'R1', 'R2', 'C1']
    box = [dict(vertices=[dict(x=-1_000_000, y=-500_000), dict(x=1_000_000, y=-500_000),
                          dict(x=1_000_000, y=500_000), dict(x=-1_000_000, y=500_000)])]  # fmt: skip
    components = [dict(reference=r, first_pad=2 * i, pad_count=2, courtyard=box) for i, r in enumerate(refs)]
    pads = []
    for i in range(len(refs)):
        for number, x in (('1', -500_000), ('2', 500_000)):
            pads.append(dict(component=i, number=number, net=-1, local=dict(x=x, y=0), size=dict(x=500_000, y=500_000)))
    for p in (0, 2, 4, 6, 8):
        pads[p]['net'] = 0
    pads[5]['net'] = 1
    branches = [dict(pad=0, amps=[1.0], entry=True), dict(pad=2, amps=[0.9]), dict(pad=6, amps=[0.02])]
    nets = [dict(name='P', width_nm=400_000, preferred_width_nm=1_000_000, clearance_nm=200_000, branch_root=0,
                 branches=branches),
            dict(name='S', width_nm=200_000, preferred_width_nm=200_000, clearance_nm=200_000)]  # fmt: skip
    devices = dict(R1=dict(kind='resistor'), R2=dict(kind='resistor'), C1=dict(kind='capacitor'))
    return dict(components=components, pads=pads, nets=nets, intent_json=json.dumps(dict(circuit_devices=devices)))


class Rails(unittest.TestCase):
    def test_legacy_sets_none_of_the_new_options(self):
        for name in ('small', 'dense'):
            recipe = flow.load_recipe(name, dict(rails='legacy'), project=None)
            settings = flow.rail_settings(recipe)
            self.assertEqual(settings['engine_options'], {})
            self.assertFalse(settings['refine'] or settings['light'] or settings['corridors'])
            self.assertFalse(any(k.startswith(('rail_', 'polish_rails')) for k in flow.engine_settings(recipe)))

    def test_planned_turns_every_part_on_and_an_explicit_option_wins(self):
        planned = flow.load_recipe('small', project=None)  # the default of small, not of dense
        self.assertEqual((planned.rails, flow.load_recipe('dense', project=None).rails), ('planned', 'legacy'))
        settings = flow.rail_settings(planned)
        self.assertEqual(settings['engine_options'],
                         dict(rail_cost='1', rail_bend_nm='1000000', rail_orders='24', polish_rails='1',
                              rail_body_pct='200', rail_pad_access='1'))  # fmt: skip
        self.assertTrue(settings['co_route'] and settings['refine'] and settings['light'] and settings['corridors'])
        self.assertEqual(flow.engine_settings(planned)['plan_power_widths'], '1')
        dense = flow.load_recipe('dense', dict(rails='planned'), project=None)
        self.assertEqual(flow.engine_settings(dense)['rail_orders'], '4')  # conservative on dense boards
        self.assertEqual(flow.engine_settings(dense)['plan_power_widths'], '2')  # hard_power_width keeps its meaning
        off = flow.load_recipe('small', dict(rail_refine=False, rail_orders=0, polish=False, rail_body_pct=0,
                                             rail_pad_access=False), project=None)  # fmt: skip
        self.assertFalse({'rail_body_pct', 'rail_pad_access'} & set(flow.engine_settings(off)))
        self.assertFalse(flow.rail_settings(off)['refine'])
        self.assertNotIn('rail_orders', flow.engine_settings(off))
        self.assertNotIn('polish_rails', flow.engine_settings(off))
        on = flow.load_recipe(
            'small', dict(rails='legacy', rail_light=True, engine_options=dict(rail_cost='0')), project=None
        )
        self.assertTrue(flow.rail_settings(on)['light'] and not flow.rail_settings(on)['refine'])
        self.assertEqual(flow.engine_settings(flow.load_recipe('small', dict(rails='planned', engine_options=dict(
            rail_cost='0')), project=None))['rail_cost'], '0')  # an explicit engine option wins  # fmt: skip
        with self.assertRaisesRegex(ValueError, 'rails = planned'):
            flow.make_recipe(dict(rails='planned', router='guided'))
        self.assertIn('refine_rail_placement', flow.stage_plan(planned, run_design()))
        self.assertNotIn('refine_rail_placement', flow.stage_plan(off, run_design()))

    def test_a_project_recipe_keeps_the_old_behaviour_for_a_board(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'boards').mkdir()
            (root / 'pcbdc.toml').write_text(
                '[project]\nboards = "boards"\n'
                '[recipe.new]\nextends = "small"\nrails = "planned"\n'
                '[recipe.old]\nextends = "new"\nrails = "legacy"\n'
            )
            self.assertTrue(flow.rail_settings(flow.load_recipe('new', project=root))['planned'])
            old = flow.load_recipe('old', project=root)
            self.assertEqual(
                flow.engine_settings(old),
                flow.engine_settings(flow.load_recipe('small', dict(rails='legacy'), project=None)),
            )

    def test_light_pads_from_stated_currents_and_device_models(self):
        rows = lowering.light_pads(rail_design())
        self.assertEqual([(r['ref'], r['pin']) for r in rows], [('R1', '1'), ('R2', '1')])
        self.assertIn('resistor', rows[0]['reason'])
        self.assertIn('stated 0.02 A', rows[1]['reason'])
        d = rail_design()
        d['nets'][0]['preferred_width_nm'] = 400_000  # not a rail: nothing is light
        self.assertEqual(lowering.light_pads(d), [])
        d = rail_design()
        d['intent_json'] = json.dumps({})  # no device models: a pad without a stated current keeps the wide track
        self.assertEqual([r['ref'] for r in lowering.light_pads(d)], ['R2'])

    def test_corridor_halos_leave_room_for_a_trunk(self):
        halos = dict(lowering.corridor_halos(rail_design(), light=[4, 6]))
        # 1.0 mm + 2 x 0.2 mm, less the 0.25 mm courtyard margin on both sides; R1, R2 have only light rail pads
        self.assertEqual(halos, {0: 900_000, 1: 900_000, 4: 900_000})

    def test_a_refinement_move_must_be_worth_it(self):
        self.assertTrue(lowering.worth_it((0, 0, 1, 100), (0, 1, 0, 50)))  # removes a conflict
        self.assertTrue(lowering.worth_it((0, 0, 0, 104), (0, 0, 1, 100)))  # removes a strained path
        self.assertFalse(lowering.worth_it((0, 0, 0, 106), (0, 0, 1, 100)))  # ... at a plan 6 % dearer
        self.assertTrue(lowering.worth_it((0, 0, 1, 97), (0, 0, 1, 100)))
        self.assertFalse(lowering.worth_it((0, 0, 1, 99), (0, 0, 1, 100)))  # 1 % is noise
        self.assertFalse(lowering.worth_it((0, 0, 2, 50), (0, 0, 1, 100)))

    def test_moves_turn_and_shift_followers_with_their_owner(self):
        d = rail_design()
        region = dict(kind='Region', grid_nm=500_000, rotations_udeg=[0, 90_000_000],
                      points=[dict(x=0, y=0), dict(x=10_000_000, y=10_000_000)])  # fmt: skip
        for c in d['components']:
            c['domain'] = region
        poses = [engine.Pose(5_000_000, 5_000_000, 0, 0), engine.Pose(7_000_000, 5_000_000, 0, 0)]
        moves = dict(lowering.rail_moves(d, poses, 0, [1]))
        self.assertEqual(len(moves), 1 + 8)
        turned = moves['rotate 90']
        self.assertEqual((turned[0]['x'], turned[0]['y'], turned[0]['angle_udeg']), (5_000_000, 5_000_000, 90_000_000))
        self.assertEqual((turned[1]['x'], turned[1]['y']), (5_000_000, 3_000_000))  # KiCad sense, as exported
        self.assertEqual(moves['shift +x 1 mm'][1]['x'], 8_000_000)
        poses[0] = engine.Pose(9_800_000, 5_000_000, 0, 0)
        self.assertNotIn('shift +x 0.5 mm', dict(lowering.rail_moves(d, poses, 0, [])))  # leaves its region


if __name__ == '__main__':
    unittest.main()
