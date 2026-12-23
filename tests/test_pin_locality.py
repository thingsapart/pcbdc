# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Native legality and saved KiCad evidence gate local pin-placement corrections."""

import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.check import check_kicad, export_kicad
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database
from pcbdc.intent import localize_pins
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,InRegion,Pin

def build():
 b=Board(NAME,outline=Outline(((0,0),(20,0),(20,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');n=b.net('N')
 for ref,position in [('C1',DOMAIN),('C2',At(7.5,10)),('J1',At(10,10)),('O1',At(12.5,10))]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},position,'test').pins(**{'1':n if ref!='O1' else None})
 b.pin_proximity('moving','C1.1','J1.1',maximum_mm=3,reason='Test movable source')
 b.pin_proximity('preserved','C2.1','J1.1',maximum_mm=3,reason='Previously met target')
 return b
"""


@requires('flatc', 'native', 'kicad')
class PinLocalityContracts(unittest.TestCase):
    def test_legal_move_avoids_obstacle_and_preserves_fixed_and_met_targets(self):
        self.run_case(False)

    def test_fixed_source_is_never_moved_to_force_a_pass(self):
        self.run_case(True)

    def test_region_boundary_is_not_crossed_or_treated_as_an_exception(self):
        self.run_case(False, restricted=True)

    def run_case(self, fixed, restricted=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            shutil.copy2(
                ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod', assets / 'Pad.kicad_mod'
            )
            name = 'fixed' if fixed else 'movable'
            domain = (
                'At(14.5,10)'
                if fixed
                else 'InRegion((14,9,18,11),grid_mm=1,rotations=(0,))'
                if restricted
                else 'InRegion((2,2,18,18),grid_mm=1,rotations=(0,))'
            )
            source = SOURCE.replace('NAME', repr(name)).replace('DOMAIN', domain)
            (root / 'boards' / f'{name}.py').write_text(source)
            bundle = root / 'bundle'
            write_bundle(name, bundle, project=root)
            with Database(bundle) as db, db.candidate() as c:
                ci = {v['reference']: i for i, v in enumerate(db.design['components'])}
                if not fixed:
                    c.set_pose(ci['C1'], dict(x=14500000, y=10000000, angle_udeg=0, bottom=0))
                before = [p.dictionary() for p in c.poses()]
                self.assertEqual(c.placement_report()['status'], 'native-legalized')
                report = localize_pins(c, max_move_mm=6)
                self.assertLessEqual(report['proposals'], 64)
                self.assertEqual(c.placement_report()['status'], 'native-legalized')
                after = [p.dictionary() for p in c.poses()]
                for ref in ('C2', 'J1', 'O1'):
                    self.assertEqual(before[ci[ref]], after[ci[ref]])
                if fixed or restricted:
                    self.assertEqual(before, after)
                    self.assertEqual(report['status'], 'locality-partial')
                else:
                    self.assertEqual(report['status'], 'locality-met')
                    self.assertTrue(report['changes'])
                    c.route(seconds=1, predicates=1)
                    pcb = root / 'checked.kicad_pcb'
                    export_kicad(c, pcb)
                    checked = check_kicad(pcb)
                    self.assertTrue(all(r['status'] == 'pass' for r in checked['connectivity']['pin_proximity']))
                    with self.assertRaisesRegex(ValueError, 'before copper'):
                        # The initialized empty route can have zero copper: use real routing first.
                        c.route(seconds=2, expansions=100000, predicates=1000000)
                        localize_pins(c)


if __name__ == '__main__':
    unittest.main()
