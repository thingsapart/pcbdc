# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Scoped layout strategies (Board.layout_strategy) and part-attached cutouts (Board.attached_cutout)."""

import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.board import DesignError, InRegion
from pcbdc.compiler import compile_design, write_bundle
from tests.support import requires_engine

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,InRegion,Pin

def build(free=False):
 b=Board('strategies',outline=Outline(((0,0),(40,0),(40,30),(0,30))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints')
 n=b.net('N')
 b.part('J1','pad','Interop:Pad',{'1':Pin('1')},At(5,5),'local').pins(**{'1':n})
 b.part('J2','pad','Interop:Pad',{'1':Pin('1')},InRegion((10,10,20,20)),'local').pins(**{'1':n})
 b.part('M1','pad','Interop:Pad',{'1':Pin('1')},At(30,15,90),'local').pins(**{'1':n})
 b.attached_cutout('M1',((2,-1),(5,-1),(5,1),(2,1)),reason='module underside')
 if free:
  b.layout_strategy('free-module',parts=['M1'],region=(24,8,36,22),rotations=(0,90),reason='test')
 return b
"""


class LayoutStrategies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.root = Path(cls.tmp.name)
        (root / 'boards').mkdir()
        (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
        assets = root / 'assets/footprints/Interop'
        assets.mkdir(parents=True)
        shutil.copy2(
            ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod', assets / 'Pad.kicad_mod'
        )
        (root / 'boards' / 'strategies.py').write_text(SOURCE)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def board(self, **args):
        from pcbdc.project import Project

        project = Project.open(self.root)
        with project.activate():
            return project.module('strategies').build(**args)

    def test_scope_resolution_and_records(self):
        b = self.board()
        b.layout_strategy('congestion-feedback', rounds=2, region=(8, 8, 22, 22), reason='corner')
        b.layout_strategy('placement-trials', trials=3, parts=['J1'], reason='trials')
        b.layout_strategy('power-feedback', rounds=1, nets=['N'], reason='power')
        b.layout_strategy('fanout-first', parts=['J2'], reason='escape')
        records = {s['kind']: s for s in b.intent['layout_strategies']}
        self.assertEqual(records['congestion-feedback']['parts'], ['J2'])  # InRegion inside the scope region
        self.assertEqual(records['congestion-feedback']['params'], {'rounds': 2})
        self.assertEqual(records['placement-trials']['parts'], ['J1'])
        self.assertEqual(records['power-feedback']['nets'], ['N'])

    def test_rejections(self):
        b = self.board()
        cases = [
            dict(kind='no-such', reason='x'),
            dict(kind='fanout-first', reason='x'),  # must name parts
            dict(kind='congestion-feedback', rounds=9, reason='x'),  # out of range
            dict(kind='congestion-feedback', reason='x'),  # missing rounds
            dict(kind='placement-trials', trials=2, nets=['N'], reason='x'),  # nets not a scope here
            dict(kind='placement-trials', trials=2, parts=['NOPE'], reason='x'),  # unknown part
            dict(kind='congestion-feedback', rounds=1, region=(35, 25, 39, 29), reason='x'),  # empty scope
            dict(kind='free-module', parts=['M1'], reason='x'),  # needs a region
            dict(kind='free-module', parts=['M1'], region=(24, 8, 36, 22), rotations=(45,), reason='x'),
            dict(kind='congestion-feedback', rounds=1, reason=''),
        ]
        for case in cases:
            kind = case.pop('kind')
            with self.subTest(kind=kind, **{k: v for k, v in case.items() if k != 'reason'}):
                with self.assertRaises(DesignError):
                    b.layout_strategy(kind, **case)

    def test_free_module_domain_and_single_scope(self):
        b = self.board(free=True)
        self.assertIsInstance(b.components['M1'].placement, InRegion)
        self.assertEqual(b.components['M1'].placement.rotations, (0, 90))
        with self.assertRaises(DesignError):
            b.layout_strategy('free-module', parts=['M1'], region=(24, 8, 36, 22), reason='again')

    def test_attached_cutout_fixed_part_becomes_outline_cutout(self):
        data, _ = compile_design('strategies', project=self.root)
        self.assertEqual(len(data['cutouts']), 1)
        xs = sorted({p['x'] for p in data['cutouts'][0]['vertices']})
        ys = sorted({p['y'] for p in data['cutouts'][0]['vertices']})
        # (2..5, -1..1) turned by 90 degrees at (30, 15): x 29..31, y 10..13
        self.assertEqual((xs[0], xs[-1], ys[0], ys[-1]), (29_000_000, 31_000_000, 10_000_000, 13_000_000))
        self.assertFalse([e for e in data['exclusions'] if 'travels' in e['reason']])

    def test_attached_cutout_free_part_travels_then_pins(self):
        data, _ = compile_design('strategies', {'free': True}, project=self.root)
        self.assertEqual(data['cutouts'], [])
        travelling = [e for e in data['exclusions'] if 'travels with M1' in e['reason']]
        self.assertEqual(sorted(e['kind'] for e in travelling), ['component', 'copper'])
        pinned, _ = compile_design('strategies', {'free': True}, project=self.root, poses={'M1': (30, 15, 90)})
        self.assertEqual(len(pinned['cutouts']), 1)
        self.assertFalse([e for e in pinned['exclusions'] if 'travels' in e['reason']])

    @requires_engine
    def test_frozen_parts_keep_their_pose_in_joint_placement(self):
        from pcbdc.engine import Database

        bundle = self.root / 'bundle-frozen'
        write_bundle('strategies', bundle, project=self.root)
        with Database(bundle) as db, db.candidate() as c:
            first = c.place_joint(seconds=5, seed=1, starts=1, moves=20_000)
            self.assertEqual(first['status'], 'native-legalized')
            refs = [comp['reference'] for comp in db.design['components']]
            j2 = refs.index('J2')
            before = c.poses()[j2]
            held = (before.x, before.y, before.angle_udeg)
            again = c.place_joint(seconds=5, seed=99, starts=1, moves=20_000, frozen=[j2])
            self.assertEqual(again['status'], 'native-legalized')
            after = c.poses()[j2]
            self.assertEqual((after.x, after.y, after.angle_udeg), held)
            with self.assertRaises(ValueError):
                c.place_joint(seconds=1, seed=1, frozen=[len(refs)])


if __name__ == '__main__':
    unittest.main()
