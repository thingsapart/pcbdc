# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A case gives the same result whatever ran before it in the same process.

Worker processes run several cases one after the other. Three kinds of state could reach a case from the one
before it: engine options a stage set and left (the cell exits, a pair switch, the previous seed's layout
profile, which the pin-swap pass then placed with), tables the engine derives from options and caches per design
(keyed by the design's address, which the next design may reuse), and a run's hard-width nets taken from other
boards. (The placement report's per-part rejections are tested here too: reading the design through a candidate
that had been moved back to the caller was a crash of the same kind, state used after its owner changed.) The flow
now puts back the run's options at the start of every case (flow.start_options), the engine
rebuilds its per-design tables whenever a design is opened or closed (the design generation), and each board's
hard-width nets are set for its own cases only."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcbdc import engine, flow
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]


def bundle(root: Path, board: str, intent: dict) -> None:
    (root / 'bundles' / board).mkdir(parents=True)
    (root / 'bundles' / board / 'design.json').write_text(json.dumps(dict(intent_json=json.dumps(intent))))


class CaseStart(unittest.TestCase):
    def setUp(self):
        self.saved = engine.options.snapshot()

    def tearDown(self):
        engine.options.restore(self.saved)

    def test_a_case_starts_from_the_run_settings_and_its_own_profile(self):
        """What the passes before the case's stages see: the same options for the first and the second case of
        a worker. Before the fix the second case's pin-swap placement saw the first case's leftovers."""
        recipe = flow.load_recipe('dense')
        seen = []

        def passes(*args, **kwargs):
            seen.append(engine.options.snapshot())
            raise RuntimeError('stop after the bundle pass')

        with tempfile.TemporaryDirectory() as tmp, patch('pcbdc.lowering.free_module_pass', passes):
            output = Path(tmp)
            bundle(output, 'main', dict(layout=dict(pretty=1)))
            engine.options.restore({})
            engine.options.set(passive_levers='1')
            engine.options.mark()
            flow.run_seed(recipe, None, flow.run_policy(recipe), output, 'main', 1)
            engine.options.set(net_exit='', pair_split_off='1', pairs='A|B|1|1')  # left by the first case's stages
            flow.run_seed(recipe, None, flow.run_policy(recipe), output, 'main', 2)
        first, second = seen
        self.assertEqual(set(first), set(second))
        self.assertNotIn('net_exit', second)
        self.assertNotIn('pair_split_off', second)
        self.assertEqual(second['passive_levers'], '1')
        self.assertTrue(first['layout_profile'].endswith('main-seed-1.json'))
        self.assertTrue(second['layout_profile'].endswith('main-seed-2.json'))

    def test_hard_width_nets_are_the_cases_own_board(self):
        recipe = flow.load_recipe('dense')
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            bundle(output, 'one', dict(power_widths=[dict(net='VIN')]))
            bundle(output, 'two', dict(power_widths=[dict(net='VBAT')]))
            engine.options.restore({})
            engine.options.mark()
            flow.start_options(recipe, output, 'one', 1)
            self.assertEqual(engine.options.get('hard_width_nets'), 'VIN')
            flow.start_options(recipe, output, 'two', 1)
            self.assertEqual(engine.options.get('hard_width_nets'), 'VBAT')

    def test_mark_and_reset(self):
        engine.options.restore({})
        engine.options.set(polish='1')
        engine.options.mark()
        engine.options.set(polish=None, route_only='X')
        engine.options.reset()
        self.assertEqual(engine.options.snapshot(), {'polish': '1'})


@requires('flatc', 'native')
class DesignGeneration(unittest.TestCase):
    def test_opening_and_closing_a_design_invalidates_per_design_tables(self):
        """The engine's per-design option tables (via sizes per net, area costs, layer costs, the layout profile)
        are rebuilt for every design opened or closed, so a design at a reused address never sees the tables of
        the one before it."""
        import os

        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database, library

        lib = library()
        generation = lambda: json.loads(lib.pcbdc_options().decode())['design_generation']
        with (
            patch.dict(os.environ, {'PCBDC_PROJECT': str(ROOT / 'tests/project')}),
            tempfile.TemporaryDirectory() as tmp,
        ):
            write_bundle('routing_fixture', Path(tmp) / 'b')
            before = generation()
            with Database(Path(tmp) / 'b'):
                opened = generation()
            closed = generation()
        self.assertGreater(opened, before)
        self.assertGreater(closed, opened)

    def test_the_placement_report_names_the_parts_with_rejected_poses(self):
        """rejected_by_part: the report is written after the placed candidate went back to the caller, so it reads
        the design through the database the placer kept (reading it through the moved candidate crashed)."""
        import os

        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        with (
            patch.dict(os.environ, {'PCBDC_PROJECT': str(ROOT / 'tests/project')}),
            tempfile.TemporaryDirectory() as tmp,
        ):
            write_bundle('routing_fixture', Path(tmp) / 'b')
            with Database(Path(tmp) / 'b') as db, db.candidate() as candidate:
                simple = candidate.place(seconds=5, seed=1)
                joint = candidate.place_joint(seconds=5, seed=1, starts=1, moves=1000)
                refs = {c['reference'] for c in db.design['components']}
        for report in (simple, joint):
            self.assertIsInstance(report['rejected_by_part'], dict)
            self.assertLessEqual(set(report['rejected_by_part']), refs)
            self.assertLessEqual(len(report['rejected_by_part']), 12)


if __name__ == '__main__':
    unittest.main()
