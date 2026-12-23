# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real copper backbones are distinct from optimistic filled-plane connectivity."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.compiler import write_bundle
from pcbdc.engine import Database, NativeError
from pcbdc.stages import review_iteration
from tests.support import requires

SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('backbone',outline=Outline(((0,0),(30,0),(30,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');g=b.net('GND');a=b.net('A');z=b.net('B')
 for ref,xy,net in [('G1',(3,3),g),('G2',(27,17),g),('G3',(3,17),g),('G4',(27,3),g),
                    ('A1',(5,10),a),('A2',(25,10),a),('B1',(15,4),z),('B2',(15,16),z)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
 b.plane(g,layer='F.Cu',reserve_layer=False,connection='solid')
 b.plane(g,layer='B.Cu',reserve_layer=False,connection='solid')
 b.route_net(g,priority=100,width_mm=.25,require_explicit_copper=True)
 b.requirement('routing-complete','hard','All exact routing and copper contracts pass')
 return b
"""


class ExplicitBackboneContracts(unittest.TestCase):
    def test_explicit_requirement_rejects_unknown_and_foreign_nets(self):
        from pcbdc import Board
        from pcbdc.board import DesignError

        board = Board('local', layers=2)
        ground = board.net('GND')
        foreign = Board('foreign', layers=2).net('GND')
        with self.assertRaisesRegex(DesignError, 'known local net'):
            board.route_net('typo', require_explicit_copper=True)
        with self.assertRaisesRegex(DesignError, 'known local net'):
            board.route_net(foreign, require_explicit_copper=True)
        board.route_net(ground, require_explicit_copper=True)

    @requires('flatc', 'native', 'kicad')
    def test_filled_plane_is_not_a_backbone_and_later_routing_preserves_real_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            fixture = Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
            shutil.copy2(fixture, assets / 'Pad.kicad_mod')
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            (root / 'boards/backbone.py').write_text(SOURCE)
            bundle = root / 'bundle'
            write_bundle('backbone', bundle, project=root)
            with Database(bundle) as db, db.candidate() as c:
                self.assertEqual(c.place(seconds=3)['status'], 'native-legalized')
                c.route(seconds=1, predicates=1)
                before = review_iteration(c, root / 'filled', 0, 'filled-only')
                ground = before['check']['connectivity']['explicit_copper'][0]
                self.assertEqual(ground['status'], 'fail')
                self.assertEqual(len(ground['groups']), 4)
                self.assertTrue(any(len(g['pads']) == 4 for g in before['check']['connectivity']['groups']))
                # Exercise the same automatic backbone phase exposed by pcbdc finish.
                from pcbdc.stages import run_case

                policy = dict(feedback_rounds=0)
                policy['global'] = dict(
                    seconds=5, expansions=1000000, connection_expansions=100000, grid_nm=200000, iterations=4
                )
                policy['probe'] = dict(seconds=2, expansions=100000, predicates=1000000, grid_nm=100000)
                policy['finish'] = dict(seconds=5, expansions=1000000, predicates=10000000, grid_nm=100000)
                with c.fork() as automatic:
                    result = run_case(automatic, root / 'automatic', policy, 1)
                    self.assertTrue(result['backbone_proved'])
                    self.assertEqual(result['outcome'], 'checked-routing-complete')
                with self.assertRaisesRegex(NativeError, 'partition disagrees'):
                    c.protect_checked_connectivity(
                        before['check']['connectivity'],
                        physical_digest=before['physical_digest'],
                        board_sha256=before['check']['board_sha256'],
                    )
                routed = c.route(seconds=10, expansions=1000000, predicates=10000000, backbone_only=True)
                nets = {m.net for m in c.copper()}
                self.assertEqual(nets, {ground['net']})
                backbone = review_iteration(c, root / 'backbone', 1, 'backbone')
                self.assertTrue(backbone['accepted'], backbone.get('selection_reasons'))
                self.assertEqual(backbone['check']['connectivity']['explicit_copper'][0]['status'], 'pass')
                self.assertEqual(backbone['check']['physical_errors'], 0)
                snapshot = root / 'backbone-only.pcst'
                c.save(snapshot)
                with db.candidate(snapshot) as restored:
                    self.assertEqual([m.dictionary() for m in c.copper()], [m.dictionary() for m in restored.copper()])
                c.protect_checked_connectivity(
                    backbone['check']['connectivity'],
                    physical_digest=backbone['physical_digest'],
                    board_sha256=backbone['check']['board_sha256'],
                )
                with self.assertRaisesRegex(NativeError, 'retained copper seed'):
                    c.route(seconds=2, fresh=True)
                for i, seed in enumerate((1, 4), 2):
                    with c.fork() as trial:
                        trial.global_plan(seconds=5, iterations=4, grid_nm=200000, seed=seed)
                        self.assertFalse(
                            any(t['net'] == ground['net'] for t in trial.global_guides().get('plane_taps', []))
                        )
                        trial.route(seconds=10, expansions=1000000, predicates=10000000, seed=seed, guided=True)
                        trial.cleanup_copper()
                        checked = review_iteration(
                            trial, root / f'crossing-{seed}', i, 'crossing-and-cleanup', previous=backbone
                        )
                        self.assertTrue(checked['accepted'], checked.get('selection_reasons'))
                        self.assertEqual(checked['check']['physical_errors'], 0)
                        self.assertEqual(checked['check']['missing_connection_records'], 0)
                        self.assertEqual(checked['check']['connectivity']['explicit_copper'][0]['status'], 'pass')
                        path = root / f'saved-{seed}.pcst'
                        trial.save(path)
                        with db.candidate(path) as restored:
                            self.assertEqual(
                                [m.dictionary() for m in trial.copper()], [m.dictionary() for m in restored.copper()]
                            )

    @requires('flatc', 'native', 'kicad')
    def test_zero_filled_opens_cannot_hide_an_unproved_explicit_net(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            fixture = Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
            shutil.copy2(fixture, assets / 'Pad.kicad_mod')
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            crossing = "('A1',(5,10),a),('A2',(25,10),a),('B1',(15,4),z),('B2',(15,16),z)"
            self.assertIn(crossing, SOURCE)
            (root / 'boards/backbone.py').write_text(SOURCE.replace(crossing, ''))
            bundle = root / 'bundle'
            write_bundle('backbone', bundle, project=root)
            with Database(bundle) as db, db.candidate() as c:
                c.place(seconds=3)
                c.route(seconds=1, predicates=1)
                checked = review_iteration(c, root / 'checked', 0, 'pour-only')
                self.assertEqual(checked['check']['physical_errors'], 0)
                self.assertEqual(checked['check']['missing_connection_records'], 0)
                self.assertEqual(checked['check']['status'], 'checked-incomplete')
                self.assertEqual(checked['check']['connectivity']['explicit_copper'][0]['status'], 'fail')
                self.assertEqual(
                    next(r for r in checked['check']['requirements'] if r['id'] == 'routing-complete')['status'], 'fail'
                )


if __name__ == '__main__':
    unittest.main()
