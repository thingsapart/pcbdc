# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Contracts for the negotiated realization path: realized plans, eviction
rounds (rip-up and diagnostic plans), scoped access realization, the raster
plane estimate and the authored via-in-pad exception."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT)]
from pcbdc import engine
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database, NativeError
from pcbdc.stages import polish_and_clean, review_iteration

ROUTE = dict(seconds=5, expansions=1000000, predicates=20000000, grid_nm=100000, seed=1, guided=True)
PLAN = dict(grid_nm=100000, seconds=5, iterations=8, seed=1)


class CleanupFollowsPolish(unittest.TestCase):
    """Polish can leave stubs, so the final cleanup comes after it; not while partner nets are held back."""

    def steps(self, **options):
        calls = []
        candidate = SimpleNamespace(
            polish_copper=lambda: calls.append('polish') or {'status': 'polished'},
            cleanup_copper=lambda: calls.append('cleanup') or {'status': 'cleaned', 'final_cleanup': True},
        )
        operation = {}
        with engine.options.scoped(**options):
            polish_and_clean(candidate, operation)
        return calls, list(operation)

    def test_order_and_held_back_partners(self):
        both = (['polish', 'cleanup'], ['polish', 'cleanup_after_polish'])
        self.assertEqual(self.steps(polish='1', pair_defer=''), both)
        self.assertEqual(self.steps(polish='1', pair_defer='D_N'), (['polish'], ['polish']))
        self.assertEqual(self.steps(polish='0', pair_defer=''), ([], []))


@requires('flatc', 'native', 'kicad')
class NegotiatedRoundContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {'PCBDC_PROJECT': str(ROOT / 'tests/project')})
        cls.environment.start()
        cls.temporary = tempfile.TemporaryDirectory(prefix='pcbdc-negotiated-')
        cls.output = Path(cls.temporary.name)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()
        cls.environment.stop()

    def test_realized_plan_then_rip_and_evict(self):
        output = self.output / 'bundle'
        write_bundle('bundle_fixture', output)
        with Database(output) as db, db.candidate() as c:
            plan = c.global_plan(planner='mst-realize', cache_directory=output / 'resources', **PLAN)
            self.assertEqual(plan['unplanned_connections'], 0)
            self.assertGreater(plan['exact_allocations'], 0)
            self.assertEqual(plan['evicted_nets'], [])
            routed = c.route(**ROUTE, fresh=True)
            self.assertEqual(routed['unresolved_pads'], 0)
            self.assertGreater(routed['detailed']['allocated_branches_realized'], 0)
            before = len(c.copper())
            # Rip one net: its copper goes, the rest stays, the state is current.
            rip = c.rip_nets([1])
            self.assertGreater(rip['removed_copper'], 0)
            self.assertEqual(len(c.copper()), before - rip['removed_copper'])
            self.assertTrue(all(m.net != 1 for m in c.copper()))
            self.assertGreater(rip['routing']['unresolved_pads'], 0)
            with self.assertRaises(ValueError):
                c.rip_nets([])
            with self.assertRaises(ValueError):
                c.rip_nets([c.net_count])
            # The diagnostic plan commits nothing and names the nets it would cross.
            diagnostic = c.global_plan(planner='mst-evict', cache_directory=output / 'resources', **PLAN)
            self.assertEqual(diagnostic['exact_allocations'], 0)
            self.assertIsInstance(diagnostic['evicted_nets'], list)
            self.assertEqual(len(c.copper()), before - rip['removed_copper'])
            # An incremental realized plan from the ripped state closes the net again.
            replan = c.global_plan(planner='mst-realize', cache_directory=output / 'resources', **PLAN)
            self.assertTrue(replan['retained_native_seed'] if 'retained_native_seed' in replan else True)
            again = c.route(**ROUTE)
            self.assertEqual(again['unresolved_pads'], 0)

    def test_raster_plane_estimate_counts_untapped_smd_pads(self):
        output = self.output / 'plane'
        write_bundle('plane_fixture', output)
        with Database(output) as db, db.candidate() as c:
            self.assertEqual(c.place(seconds=3)['status'], 'native-legalized')
            c.route(seconds=1, predicates=1, seed=1)
            islands = c.plane_islands()
            planes = islands['planes']
            self.assertEqual(len(planes), 1)
            ground = planes[0]
            # Two PTH pads sit on the plane; the SMD pad has no tap yet.
            self.assertGreaterEqual(ground['on_main_island'], 2)
            self.assertGreaterEqual(ground['isolated_terminals'], 1)
            self.assertEqual(ground['terminals'], ground['on_main_island'] + ground['isolated_terminals'])

    def test_scoped_access_realization_keeps_the_ledger_complete(self):
        output = self.output / 'access'
        write_bundle('access_fixture', output)
        with Database(output) as db, db.candidate() as c:
            c.route(seconds=1, predicates=1, seed=1)
            source = review_iteration(c, output / 'source', 0, 'source', checker='native', artifacts='check-only')
            self.assertTrue(source['accepted'], source.get('selection_reasons'))
            c.protect_checked_connectivity(
                source['check']['connectivity'],
                physical_digest=source['physical_digest'],
                board_sha256=source['physical_digest'],
            )
            scope = [0, 1]  # two pins of U1
            with self.assertRaises(ValueError):
                c.package_access_realize(seconds=5, pads=[], diagnostics='summary')
            result = c.package_access_realize(seconds=5, pads=scope, diagnostics='summary')
            self.assertEqual(result['scope_pads'], 2)
            state = result['state']
            self.assertTrue(state['active'])
            self.assertEqual(state['required_terminals'], 8)
            self.assertEqual(
                state['uncovered']
                + state['realized_channels']
                + state['retained_plane_boundaries']
                + state['retained_terminal_witnesses'],
                8,
            )
            self.assertGreaterEqual(state['uncovered'], 6)
            self.assertGreater(len(c.copper()), 0)
            # Routing on top of the scoped state keeps its ledger valid and finishes.
            plan = c.global_plan(planner='mst-realize', cache_directory=output / 'resources', **PLAN)
            routed = c.route(**ROUTE)
            self.assertEqual(routed['unresolved_pads'], 0)

    def test_via_in_pad_is_authored_per_pad_and_validated(self):
        source = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('vip',outline=Outline(((0,0),(20,0),(20,12),(0,12))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');g=b.net('GND')
 for ref,x in [('A',4),('B',16)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(x,6),'test').pins(**{'1':g})
 b.allow_via_in_pad('A',pins=['1'])
 EXTRA
 return b
"""
        for extra, ok in (
            ('pass', True),
            ("b.allow_via_in_pad('B',pins=['9'])", False),
            ("b.allow_via_in_pad('C',pins=['1'])", False),
        ):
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
                (root / 'boards/vip.py').write_text(source.replace('EXTRA', extra))
                if not ok:
                    with self.assertRaisesRegex(ValueError, 'allow_via_in_pad'):
                        write_bundle('vip', root / 'bundle', project=root)
                    continue
                write_bundle('vip', root / 'bundle', project=root)
                design = json.loads((root / 'bundle/design.json').read_text())
                flags = {design['components'][p['component']]['reference']: p['via_in_pad'] for p in design['pads']}
                self.assertEqual(flags, {'A': True, 'B': False})


if __name__ == '__main__':
    unittest.main()
