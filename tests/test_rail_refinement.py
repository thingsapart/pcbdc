# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""lowering.refine_rails on a board whose cell has laid copper (native engine, no KiCad).

The refinement judges moves on candidates whose parts have moved, and such a candidate refuses to hand out its
copper until it is routed again, and routing it again drops the copper of every net a moved part is on. The laid copper
must therefore be read before the first move and laid again after the last one. The free part starts at the far end of its
window, so there is a cheaper place to find."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]

BOARD = """from pathlib import Path
from pcbdc.board import Board, At, InRegion, Pin
from pcbdc.physical import Outline, Stackup, Fabrication

def build():
    board = Board('rails', outline=Outline(((0, 0), (30, 0), (30, 20), (0, 20))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('footprints')
    rail = board.net('A')
    pad = lambda ref, at: board.part(ref, 'terminal', 'Interop:Pad', {'1': Pin('1')}, at, 'test').pins(**{'1': rail})
    pad('U1', At(6, 10))
    pad('C1', InRegion((2, 2, 18, 18)))
    pad('R1', InRegion((16, 4, 26, 16), grid_mm=0.5, preferred=(26, 16)))
    board.route_net(rail, width_mm=0.4, preferred_width_mm=1.0, role='power')
    board.cell('U1', {'C1': (-3, 0, 0)}, tracks=[(rail, 1.0, ((0, 0), (-3, 0)))], reason='test')
    return board
"""


@requires('flatc', 'native')
class RailRefinement(unittest.TestCase):
    def refine(self, **budget):
        from pcbdc import engine, flow, lowering
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        with tempfile.TemporaryDirectory(prefix='pcbdc-rails-') as temporary:
            root = Path(temporary)
            designs = root / 'designs'
            (designs / 'footprints/Interop').mkdir(parents=True)
            (designs / '__init__.py').touch()
            (designs / 'rails.py').write_text(BOARD)
            (root / 'pcbdc.toml').write_text('[project]\nname="rails"\ndesigns="designs"\n')
            footprint = ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
            (designs / 'footprints/Interop/Pad.kicad_mod').write_text(footprint.read_text())
            bundle = root / 'bundle'
            with patch.dict(os.environ, {'PCBDC_PROJECT': str(root)}):
                write_bundle('rails', bundle, {}, project=root)
            recipe = flow.load_recipe('small', project=None)
            saved = engine.options.snapshot()  # only this test's settings: none left by other tests
            engine.options.restore(dict(flow.engine_settings(recipe), **lowering.placement_options(bundle)))
            try:
                with Database(bundle) as db, db.candidate() as candidate:
                    placed = candidate.place_joint(seconds=10, seed=1, starts=1, moves=1000)
                    self.assertEqual(placed['status'], 'native-legalized')
                    names = [c['reference'] for c in db.design['components']]
                    # The far corner of its window, whatever the placer chose: a move must be worth making.
                    far = dict(candidate.poses()[names.index('R1')].dictionary(), x=26_000_000, y=16_000_000)
                    candidate.set_pose(names.index('R1'), far)
                    laid = lowering.lay_cell_copper(candidate, db.design, seed=1)
                    self.assertEqual((laid['authored'], laid['authored_refused']), (1, 0))
                    before = [r.dictionary() for r in candidate.copper()]
                    case = SimpleNamespace(
                        candidate=candidate, db=db, recipe=recipe, report=dict(cell_copper=laid), route_seed=1,
                        plan_grid_nm=100_000, policy=flow.run_policy(recipe),
                    )  # fmt: skip
                    report = lowering.refine_rails(case, **dict(dict(plans=150, seconds=60, orders=1), **budget))
                    candidate.route(seconds=1, predicates=1, seed=1)  # as the review does: what is laid must be current
                    return report, before, [r.dictionary() for r in candidate.copper()]
            finally:
                engine.options.restore(saved)

    def test_a_board_with_laid_cell_copper_is_refined_and_keeps_it(self):
        report, before, after = self.refine()
        self.assertEqual(report['stopped'], 'converged')
        self.assertEqual({m['reference'] for m in report['accepted']}, {'R1'})
        self.assertLess(report['score_after'], report['score_before'])
        self.assertEqual(json.dumps(after), json.dumps(before))  # the cell's copper is still there, unchanged

    def test_the_plan_count_is_the_budget(self):
        report, _, _ = self.refine(plans=3)
        self.assertEqual((report['plans'], report['stopped']), (3, 'plans'))


if __name__ == '__main__':
    unittest.main()
