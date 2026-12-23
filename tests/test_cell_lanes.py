# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A cell's copper lanes admit only the cell's members.

The lanes are where the cell's authored vias and tracks go. A part the owner merely owns (declared, or by the
default ownership of local nets) used to be admitted there too, so the placer could put it on a cell via, and
that via was then refused when the cell copper was laid. The board below holds such a part in a window that lies
wholly inside a lane: it must find no legal pose, while a cell member may stand in a lane."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]

BOARD = """from pathlib import Path
from pcbdc.board import Board, At, InRegion, Pin
from pcbdc.physical import Outline, Stackup, Fabrication

def build(member_in_lane=False, owned_in_lane=True):
    board = Board('lanes', outline=Outline(((0, 0), (20, 0), (20, 20), (0, 20))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('footprints')
    pad = lambda ref, at, net: board.part(ref, 'terminal', 'Interop:Pad', {'1': Pin('1')}, at, 'test').pins(**{'1': net})
    pad('U1', At(10, 10), board.net('A'))
    pad('C1', InRegion((2, 2, 18, 18)), board.net('B'))
    window = (14, 9.9, 14.1, 10.1) if owned_in_lane else (16, 16, 16.1, 16.1)
    pad('R1', InRegion(window, grid_mm=0.05), board.net('C'))
    board.owns('U1', 'R1')
    slot = (4, 0, 0) if member_in_lane else (-3, 0, 0)
    board.cell('U1', {'C1': slot}, reason='test', keepouts=[(3, -1, 5, 1)])
    return board
"""


@requires('flatc', 'native')
class CellLanes(unittest.TestCase):
    def place(self, **build_args):
        from pcbdc import engine, lowering
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        with tempfile.TemporaryDirectory(prefix='pcbdc-lanes-') as temporary:
            root = Path(temporary)
            designs = root / 'designs'
            (designs / 'footprints/Interop').mkdir(parents=True)
            (designs / '__init__.py').touch()
            (designs / 'lanes.py').write_text(BOARD)
            (root / 'pcbdc.toml').write_text('[project]\nname="lanes"\ndesigns="designs"\n')
            footprint = ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
            (designs / 'footprints/Interop/Pad.kicad_mod').write_text(footprint.read_text())
            bundle = root / 'bundle'
            with patch.dict(os.environ, {'PCBDC_PROJECT': str(root)}):
                write_bundle('lanes', bundle, build_args, project=root)
            saved = engine.options.snapshot()  # only this test's settings: none left by other tests
            engine.options.restore(
                dict(passive_levers='1', cluster_placement='1', **lowering.placement_options(bundle))
            )
            try:
                with Database(bundle) as db, db.candidate() as candidate:
                    result = candidate.place_joint(seconds=10, seed=1, starts=1, moves=1000)
                    poses = {c['reference']: p.dictionary() for c, p in zip(db.design['components'], candidate.poses())}
            finally:
                engine.options.restore(saved)
            return result, poses

    def test_an_owned_part_finds_no_pose_in_a_lane(self):
        result, _ = self.place()
        self.assertNotEqual(result['status'], 'native-legalized', json.dumps(result)[:400])

    def test_a_member_may_stand_in_a_lane(self):
        result, _ = self.place(member_in_lane=True, owned_in_lane=False)
        self.assertEqual(result['status'], 'native-legalized', json.dumps(result)[:400])
        refusals = ' '.join(((result.get('joint') or {}).get('cells') or {}).get('refusals') or [])
        self.assertNotIn('exclusion', refusals)  # the lane does not refuse the member its slot


if __name__ == '__main__':
    unittest.main()
