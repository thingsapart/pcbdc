# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Scarce routing capacity must preserve declared signal priority."""

import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.compiler import write_bundle
from pcbdc.engine import Database
from pcbdc.stages import review_iteration
from tests.support import requires

SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('priority',outline=Outline(((0,0),(20,0),(20,20),(0,20))),stackup=Stackup(2,routing_layers=('F.Cu',)),fabrication=Fabrication())
 b.footprints_from('footprints');a=b.net('A');z=b.net('B')
 for ref,xy,net in [('A1',(.65,10),a),('A2',(19.35,10),a),('A3',(3,6),a),('B1',(10,.65),z),('B2',(10,19.35),z)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
 b.route_net(a,priority=PA,role='signal');b.route_net(z,priority=PB,role='signal')
 return b
"""


@requires('flatc', 'native', 'kicad')
class RoutePriorityContracts(unittest.TestCase):
    def test_priority_beats_branch_count_when_only_one_crossing_can_fit(self):
        for high in ('A', 'B'):
            with self.subTest(high=high), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'boards').mkdir()
                assets = root / 'assets/footprints/Interop'
                assets.mkdir(parents=True)
                fixture = Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
                shutil.copy2(fixture, assets / 'Pad.kicad_mod')
                (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
                (root / 'boards/priority.py').write_text(
                    SOURCE.replace('PA', '80' if high == 'A' else '10').replace('PB', '80' if high == 'B' else '10')
                )
                bundle = root / 'bundle'
                write_bundle('priority', bundle, project=root)
                with Database(bundle) as db, db.candidate() as c:
                    c.place(seconds=3)
                    c.global_plan(planner='negotiated', grid_nm=100000, seconds=5, iterations=4, seed=1)
                    guides = c.global_guides()
                    net = next(i for i, n in enumerate(db.design['nets']) if n['name'] == high)
                    tasks = [t for t in guides['coordination']['tasks'] if any(b['net'] == net for b in t['branches'])]
                    self.assertTrue(tasks)
                    self.assertTrue(all(t['admitted'] for t in tasks), tasks)
                    c.route(seconds=3, expansions=500000, predicates=5000000, guided=True)
                    checked = review_iteration(c, root / 'checked', 0, 'priority')
                    self.assertEqual(checked['check']['physical_errors'], 0)
                    groups = [g for g in checked['check']['connectivity']['groups'] if g['net'] == net]
                    self.assertEqual(len(groups), 1, groups)
                    self.assertGreater(checked['check']['missing_connection_records'], 0)


if __name__ == '__main__':
    unittest.main()
