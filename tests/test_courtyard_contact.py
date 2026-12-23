# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Native placement agrees with exact KiCad courtyard contact semantics."""

import tempfile
import unittest
from pathlib import Path

from pcbdc.check import check_kicad, export_kicad
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]


@requires('flatc', 'native', 'kicad')
class CourtyardContact(unittest.TestCase):
    def test_contact_overlap_and_copper(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-courtyard-') as temporary:
            root = Path(temporary)
            designs = root / 'designs'
            designs.mkdir()
            (designs / '__init__.py').touch()
            (root / 'pcbdc.toml').write_text('[project]\nname="contact-test"\ndesigns="designs"\n')
            (designs / 'contact.py').write_text("""from pathlib import Path
from pcbdc.board import Board
from pcbdc.board import At, Pin
from pcbdc.physical import Outline, Stackup, Fabrication

def build(x=6.2, y=5, angle=0, pad=0.8):
    board = Board('contact', outline=Outline(((0,0),(20,0),(20,20),(0,20))),
                  stackup=Stackup(2), fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('footprints')
    for ref, xy, rotation in [('J1',(5,5),0),('J2',(x,y),angle)]:
        net = board.net(ref)
        board.part(ref,'terminal','Interop:Pad',{'1':Pin('1')},At(*xy,rotation),'test').pins(**{'1':net})
    return board
""")
            footprints = designs / 'footprints/Interop'
            footprints.mkdir(parents=True)
            footprint = (ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod').read_text()
            cases = [
                ('edge', 6.2, 5, 0, True),
                ('corner', 6.2, 6.2, 0, True),
                ('rotated-edge', 6.2, 5, 90, True),
                ('rotated-corner', 6.2, 6.2, 180, True),
                ('gap', 6.21, 5, 0, True),
                ('overlap', 6.19, 5, 0, False),
                ('one-nm-gap', 6.200001, 5, 0, True),
                ('one-nm-overlap', 6.199999, 5, 0, False),
                ('copper', 6.2, 5, 0, False),
            ]
            for name, x, y, angle, accepted in cases:
                with self.subTest(name=name):
                    (footprints / 'Pad.kicad_mod').write_text(
                        footprint.replace('(size 0.8 0.8)', '(size 1.4 1.4)') if name == 'copper' else footprint
                    )
                    bundle = root / name
                    write_bundle('contact', bundle, dict(x=x, y=y, angle=angle), project=root)
                    with Database(bundle) as db, db.candidate() as candidate:
                        before = [p.dictionary() for p in candidate.poses()]
                        result = candidate.place(seconds=2, seed=1)
                        self.assertEqual(result['status'] == 'native-legalized', accepted, result)
                        self.assertEqual([p.dictionary() for p in candidate.poses()], before)
                        # KiCad has its own geometric tolerance; test nm cases
                        # natively and compare clearly separated cases independently.
                        if name.startswith('one-nm-'):
                            continue
                        pcb = bundle / 'contact.kicad_pcb'
                        export_kicad(candidate, pcb)
                        checked = check_kicad(pcb)
                        self.assertEqual(checked['physical_errors'] == 0, accepted, checked)
                        if name == 'edge':
                            with db.candidate() as constrained:
                                strict = constrained.place_joint(seconds=2, starts=1, moves=1, hard_halos=[(0, 20000)])
                                self.assertNotEqual(strict['status'], 'native-legalized')
