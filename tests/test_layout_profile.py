# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The layout profile is a second track of numbers, not a second engine: the
default profile is byte-identical to no profile; the pretty profile places and
routes legally; malformed profiles are refused with a reason."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcbdc import engine
from tests.support import requires_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT)]
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database, NativeError

PROFILES = ROOT / 'benchmarks/profiles'


@requires_engine
class LayoutProfileContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {'PCBDC_PROJECT': str(ROOT / 'tests/project')})
        cls.environment.start()
        cls.temporary = tempfile.TemporaryDirectory(prefix='pcbdc-profile-')
        cls.output = Path(cls.temporary.name)
        write_bundle('bundle_fixture', cls.output / 'bundle')

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()
        cls.environment.stop()

    def placed(self, profile):
        with engine.options.scoped(layout_profile=str(profile) if profile else None):
            with Database(self.output / 'bundle') as db, db.candidate() as c:
                self.assertEqual(c.place(seconds=3, seed=1)['status'], 'native-legalized')
                digest = c.report()['physical_digest']
                plan = c.global_plan(
                    planner='mst-realize',
                    grid_nm=100000,
                    seconds=5,
                    iterations=8,
                    seed=1,
                    cache_directory=self.output / 'resources',
                )
                routed = c.route(
                    seconds=5, expansions=1000000, predicates=20000000, grid_nm=100000, seed=1, guided=True, fresh=True
                )
                return digest, plan['unplanned_connections'], routed['unresolved_pads'], len(c.copper())

    def test_default_profile_is_byte_identical_to_no_profile(self):
        bare = self.placed(None)
        default = self.placed(PROFILES / 'default.json')
        self.assertEqual(bare, default)

    def test_pretty_profile_places_and_routes(self):
        digest, unplanned, unresolved, copper = self.placed(PROFILES / 'pretty.json')
        self.assertEqual(unplanned, 0)
        self.assertEqual(unresolved, 0)
        self.assertGreater(copper, 0)

    def test_board_layout_overrides_land_in_intent(self):
        import shutil

        source = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('lay',outline=Outline(((0,0),(20,0),(20,12),(0,12))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');g=b.net('GND')
 for ref,x in [('A',4),('B',16)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(x,6),'test').pins(**{'1':g})
 b.layout(pretty=0.5,w_chain=2,cluster_stagger=False)
 EXTRA
 return b
"""
        import json as _json

        for extra, ok in (('pass', True), ('b.layout(nope=1)', False), ('b.layout(pretty=-1)', False)):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'boards').mkdir()
                assets = root / 'assets/footprints/Interop'
                assets.mkdir(parents=True)
                shutil.copy2(
                    ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod',
                    assets / 'Pad.kicad_mod',
                )
                (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
                (root / 'boards/lay.py').write_text(source.replace('EXTRA', extra))
                if not ok:
                    with self.assertRaises(Exception):
                        write_bundle('lay', root / 'bundle', project=root)
                    continue
                write_bundle('lay', root / 'bundle', project=root)
                design = _json.loads((root / 'bundle/design.json').read_text())
                self.assertEqual(
                    _json.loads(design['intent_json'])['layout'], dict(pretty=0.5, w_chain=2, cluster_stagger=False)
                )

    def test_malformed_profiles_are_refused(self):
        for text, why in (
            ('[1]', 'object'),
            ('{"grid_nm": "x"}', 'number'),
            ('{"nope": 1}', 'Unknown'),
            ('{"via_cost_scale": 0}', 'range'),
        ):
            with self.subTest(text=text):
                path = self.output / 'bad.json'
                path.write_text(text)
                with (
                    engine.options.scoped(layout_profile=str(path)),
                    Database(self.output / 'bundle') as db,
                    db.candidate() as c,
                ):
                    with self.assertRaisesRegex(NativeError, why):
                        c.place(seconds=1, seed=1)


if __name__ == '__main__':
    unittest.main()
