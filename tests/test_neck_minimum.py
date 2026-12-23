# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Per-layer neck minimum (route_net neck_min_mm): validation, serialisation and the native width rule."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import Board, Fabrication, Outline, Stackup
from pcbdc.board import DesignError
from tests.support import requires_engine

FIXTURE = Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop'

SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('necks',outline=Outline(((0,0),(30,0),(30,20),(0,20))),stackup=Stackup(4),fabrication=Fabrication())
 b.footprints_from('footprints');p=b.net('P');q=b.net('Q')
 for ref,xy,net in [('P1',(4,6),p),('P2',(26,6),p),('Q1',(4,14),q),('Q2',(26,14),q)]:
  b.part(ref,'pad','Interop:PadTH',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
 b.route_net(p,layers=['In1.Cu'],width_mm=.25,neck_min_mm={'In1.Cu':.6})
 b.route_net(q,layers=['In1.Cu'],width_mm=.25)
 return b
"""


def board():
    b = Board('n', outline=Outline(((0, 0), (10, 0), (10, 10), (0, 10))), stackup=Stackup(4), fabrication=Fabrication())
    return b, b.net('P')


def project(tmp):
    root = Path(tmp)
    (root / 'boards').mkdir()
    assets = root / 'assets/footprints/Interop'
    assets.mkdir(parents=True)
    shutil.copy2(FIXTURE / 'PadTH.kicad_mod', assets / 'PadTH.kicad_mod')
    (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
    (root / 'boards/necks.py').write_text(SOURCE)
    return root


class NeckMinimumPolicy(unittest.TestCase):
    def test_policy_is_recorded(self):
        b, p = board()
        b.route_net(p, width_mm=0.25, preferred_width_mm=1.0, neck_min_mm={'In1.Cu': 0.8})
        self.assertEqual(b.routing['net_policies']['P']['neck_min_mm'], {'In1.Cu': 0.8})

    def test_absent_by_default(self):
        b, p = board()
        b.route_net(p, width_mm=0.25, preferred_width_mm=1.0)
        self.assertNotIn('neck_min_mm', b.routing['net_policies']['P'])

    def test_rejects_bad_values(self):
        for bad in (
            {'In7.Cu': 0.8},
            {'In1.Cu': 0},
            {'In1.Cu': -1},
            {'In1.Cu': True},
            {'In1.Cu': '0.8'},
            {'In1.Cu': float('nan')},
            {},
            [('In1.Cu', 0.8)],
        ):
            b, p = board()
            with self.assertRaises(DesignError, msg=repr(bad)):
                b.route_net(p, width_mm=0.25, neck_min_mm=bad)
            self.assertNotIn('P', b.routing.get('net_policies', {}))  # a rejected call leaves no policy

    def test_serialised_per_layer_and_absent_elsewhere(self):
        from pcbdc.compiler import compile_design

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            with mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}):
                data, _ = compile_design('necks', project=root)
            names = [l['name'] for l in data['layers']]
            nets = {n['name']: n for n in data['nets']}
            expected = [600_000 if l == 'In1.Cu' else 0 for l in names]
            self.assertEqual(nets['P']['neck_min_nm'], expected)
            self.assertNotIn('neck_min_nm', nets['Q'])  # unchanged format without the policy

    def test_direct_policy_edit_is_validated_at_compile(self):
        from pcbdc.compiler import compile_design

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            (root / 'boards/necks.py').write_text(
                SOURCE.replace(
                    ' return b\n', " b.routing['net_policies']['Q']['neck_min_mm']={'In9.Cu':.6}\n return b\n"
                )
            )
            with (
                mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}),
                self.assertRaisesRegex(ValueError, 'unknown copper layer'),
            ):
                compile_design('necks', project=root)


class NeckMinimumNative(unittest.TestCase):
    @requires_engine
    def test_no_track_on_the_layer_below_the_minimum(self):
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            bundle = root / 'bundle'
            write_bundle('necks', bundle, project=root)
            with Database(bundle) as db, db.candidate() as c:
                c.place(seconds=2)
                c.route(seconds=2, predicates=1_000_000)
                index = {n['name']: i for i, n in enumerate(db.design['nets'])}
                layer = [l['name'] for l in db.design['layers']].index('In1.Cu')
                tracks = [m for m in c.copper() if not m.drill_nm and m.layers == 1 << layer]
                p = [m.width_nm for m in tracks if m.net == index['P']]
                q = [m.width_nm for m in tracks if m.net == index['Q']]
                self.assertTrue(p and q, 'both nets route on In1 only')
                self.assertGreaterEqual(min(p), 600_000)
                self.assertEqual(min(q), 250_000)  # a net without the policy keeps its declared width


if __name__ == '__main__':
    unittest.main()
