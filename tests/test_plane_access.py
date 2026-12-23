# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Opt-in SMD access vias complement independently filled dual-plane copper."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.compiler import compile_design, write_bundle
from pcbdc.engine import Database
from pcbdc.physical import Plane
from pcbdc.stages import review_iteration
from tests.support import requires

SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('plane_access',outline=Outline(((0,0),(20,0),(20,12),(0,12))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');g=b.net('GND')
 for ref,x in [('A',4),('B',16)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(x,6),'test').pins(**{'1':g})
 b.plane(g,layer='F.Cu',connection='solid',reserve_layer=False,prefer_access_vias=PREFER)
 BACK
 return b
"""


class PlaneAccessContracts(unittest.TestCase):
    def project(self, root, prefer, back=True):
        (root / 'boards').mkdir()
        assets = root / 'assets/footprints/Interop'
        assets.mkdir(parents=True)
        fixture = Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
        shutil.copy2(fixture, assets / 'Pad.kicad_mod')
        (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
        (root / 'boards/plane_access.py').write_text(
            SOURCE.replace('PREFER', repr(prefer)).replace(
                'BACK', "b.plane(g,layer='B.Cu',connection='solid',reserve_layer=False)" if back else 'pass'
            )
        )

    def test_invalid_preference_is_explicit_and_requires_another_plane(self):
        with self.assertRaises(ValueError):
            Plane('GND', 'F.Cu', prefer_access_vias='yes').to_dict()
        self.assertNotIn('prefer_access_vias', Plane('GND', 'F.Cu').to_dict())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.project(root, True, False)
            with self.assertRaisesRegex(ValueError, 'another same-net plane'):
                compile_design('plane_access', project=root)

    @requires('flatc', 'native', 'kicad')
    def test_control_and_via_preference_export_and_persist(self):
        counts = []
        for prefer in (False, True):
            with self.subTest(prefer=prefer), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.project(root, prefer)
                bundle = root / 'bundle'
                write_bundle('plane_access', bundle, project=root)
                with Database(bundle) as db, db.candidate() as c:
                    self.assertEqual(c.place(seconds=3)['status'], 'native-legalized')
                    c.route(seconds=1, predicates=1)
                    baseline = review_iteration(c, root / 'baseline', 0, 'baseline')
                    self.assertTrue(baseline['accepted'])
                    c.protect_checked_connectivity(
                        baseline['check']['connectivity'],
                        physical_digest=baseline['physical_digest'],
                        board_sha256=baseline['check']['board_sha256'],
                    )
                    access = c.package_access_realize(seconds=5, plane_taps_first=True, diagnostics='summary')
                    counts.append(sum(bool(m.drill_nm) for m in c.copper()))
                    checked = review_iteration(c, root / 'checked', 1, 'access', previous=baseline)
                    self.assertTrue(checked['accepted'], checked.get('selection_reasons'))
                    self.assertEqual(checked['check']['physical_errors'], 0)
                    self.assertEqual(checked['check']['missing_connection_records'], 0)
                    path = root / 'saved.pcst'
                    c.save(path)
                    with db.candidate(path) as restored:
                        self.assertEqual(
                            [m.dictionary() for m in c.copper()], [m.dictionary() for m in restored.copper()]
                        )
                    self.assertEqual('physical-plane-access-v1' in db.design['required_capabilities'], prefer)
        self.assertEqual(counts[0], 0)
        self.assertGreaterEqual(counts[1], 2)

    @requires('flatc', 'native', 'kicad')
    def test_regional_plane_reaches_distant_terminal_by_track(self):
        # The B.Cu pour covers pad A only; pad B, 8 mm beyond it, is planned as a track into the pour. The planner does
        # that, so the test plans first: an unplanned route joins the two pads directly and never uses the pour.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            shutil.copy2(
                Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod',
                assets / 'Pad.kicad_mod',
            )
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            (root / 'boards/plane_access.py').write_text(
                SOURCE.replace(
                    "b.plane(g,layer='F.Cu',connection='solid',reserve_layer=False,prefer_access_vias=PREFER)",
                    "b.plane(g,layer='B.Cu',rect=(0.5,0.5,8,11.5),connection='solid',reserve_layer=False)",
                ).replace('BACK', 'pass')
            )
            bundle = root / 'bundle'
            write_bundle('plane_access', bundle, project=root)
            with Database(bundle) as db, db.candidate() as c:
                self.assertEqual(c.place(seconds=3)['status'], 'native-legalized')
                c.global_plan(planner='mst-realize', grid_nm=100000, seconds=5, iterations=4, seed=1)
                taps = {tap['pad']: (tap['x'], tap['y']) for tap in c.global_guides()['plane_taps'] if tap['planned']}
                self.assertEqual(set(taps), {0, 1})
                for x, y in taps.values():  # the tap of pad B too lies on the pour, 8 mm from its pad
                    self.assertTrue(500_000 < x < 8_000_000 and 500_000 < y < 11_500_000, (x, y))
                c.route(seconds=5, predicates=5_000_000, seed=1, guided=True)
                # Each pad has a track to its own via and nothing else: only the pour joins the two.
                vias = {(m.x1, m.y1) for m in c.copper() if m.drill_nm}
                tracks = {frozenset([(m.x1, m.y1), (m.x2, m.y2)]) for m in c.copper() if not m.drill_nm}
                self.assertEqual(vias, set(taps.values()))
                self.assertEqual(tracks, {frozenset([(p.x, p.y), taps[i]]) for i, p in enumerate(c.pads())})
                checked = review_iteration(c, root / 'checked', 0, 'regional')
                self.assertEqual(checked['check']['physical_errors'], 0)
                self.assertEqual(checked['check']['missing_connection_records'], 0)


if __name__ == '__main__':
    unittest.main()
