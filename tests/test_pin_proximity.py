# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Locality evidence must come from the exact saved KiCad board."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.check import check_kicad, export_kicad
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board(NAME,outline=Outline(((0,0),(20,0),(20,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints')
 n=b.net('N')
 for ref,x in [('J1',5),('J2',SECOND)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(x,10),'local').pins(**{'1':n})
 b.pin_proximity('local','J1.1','J2.1',maximum_mm=3,reason='Test exact pad spacing')
 return b
"""


@requires('flatc', 'native', 'kicad')
class PinProximityContract(unittest.TestCase):
    def test_saved_geometry_reports_pass_and_fail_without_claiming_routed_loops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            shutil.copy2(
                ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod', assets / 'Pad.kicad_mod'
            )
            for name, x, status in [('close', 7, 'pass'), ('remote', 10, 'fail')]:
                (root / 'boards' / f'{name}.py').write_text(
                    SOURCE.replace('NAME', repr(name)).replace('SECOND', str(x))
                )
                bundle = root / name
                write_bundle(name, bundle, project=root)
                with Database(bundle) as db, db.candidate() as candidate:
                    candidate.place(seconds=2, seed=1)
                    pcb = root / name / 'checked.kicad_pcb'
                    export_kicad(candidate, pcb)
                    report = check_kicad(pcb)
                    evidence = report['connectivity']['pin_proximity'][0]
                    self.assertEqual(evidence['status'], status)
                    self.assertAlmostEqual(evidence['distance_nm'], (x - 5) * 1e6, delta=2)
                    self.assertEqual(report['requirements'][0]['status'], status)
                    self.assertEqual(bool(report['blocking_requirements']), status == 'fail')
                    self.assertFalse(report['design_verified'])


if __name__ == '__main__':
    unittest.main()
