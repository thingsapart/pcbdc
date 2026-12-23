# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real planner equivalence and exact checked-artifact publication contracts."""

import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcbdc.project import file_digest
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database, NativeError
from pcbdc.stages import planner_summary, review_iteration
from pcbdc.views import render_channels, render_coordinated
from tests.support import requires

PROJECT = Path(__file__).resolve().parent / 'project'


@requires('flatc', 'native', 'kicad')
class PlannerPublicationContracts(unittest.TestCase):
    def test_native_summary_and_final_views_preserve_planning_and_routing(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-plan-modes-') as tmp:
            root = Path(tmp)
            write_bundle('bundle_fixture', root / 'bundle', project=PROJECT)
            with Database(root / 'bundle') as db:
                for planner in ('coordinated', 'negotiated'):
                    outcomes = {}
                    views = {}
                    summaries = {}
                    copper = {}
                    for mode in ('full', 'final', 'summary'):
                        with db.candidate() as candidate:
                            result = candidate.global_plan(
                                planner=planner, grid_nm=200000, seconds=60, iterations=4, seed=1, diagnostics=mode
                            )
                            self.assertNotIn(result['termination'], ('deadline', 'geometry-budget'))
                            summaries[mode] = candidate.global_guides(summary=True)
                            outcomes[mode] = {
                                k: result[k]
                                for k in (
                                    'termination',
                                    'required_branches',
                                    'unplanned_connections',
                                    'conflicting_task_pairs',
                                    'admitted_branches',
                                    'iterations_completed',
                                )
                            }
                            if mode == 'summary':
                                self.assertNotIn('coordination', summaries[mode])
                                with self.assertRaisesRegex(NativeError, 'summary diagnostics only'):
                                    candidate.global_guides()
                            else:
                                data = candidate.global_guides()
                                self.assertEqual(planner_summary(data), summaries[mode])
                                if mode == 'final':
                                    self.assertLess(len(json.dumps(data)), len(json.dumps(full_data)))
                                    self.assertEqual(data['guides'], full_data['guides'])
                                    self.assertEqual(data['plane_taps'], full_data['plane_taps'])
                                    self.assertEqual(len(data['coordination']['iterations']), 1)
                                else:
                                    full_data = data
                                views[mode] = [
                                    render_coordinated(
                                        candidate, data, root / planner / mode / 'allocation', final_only=True
                                    )['png_sha256'],
                                    render_channels(candidate, data, root / planner / mode / 'channels')['png_sha256'],
                                ]
                            candidate.route(seconds=30, expansions=10000, predicates=1000000, seed=1, guided=True)
                            copper[mode] = [c.dictionary() for c in candidate.copper()]
                    self.assertEqual(outcomes['full'], outcomes['final'])
                    self.assertEqual(outcomes['full'], outcomes['summary'])
                    self.assertEqual(summaries['full']['iterations'], summaries['final']['iterations'])
                    self.assertEqual(summaries['full']['iterations'], summaries['summary']['iterations'])
                    self.assertEqual(copper['full'], copper['final'])
                    self.assertEqual(copper['full'], copper['summary'])
                    self.assertEqual(views['full'], views['final'])

    def test_exact_publication_reuses_only_intact_live_evidence(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-publish-') as tmp:
            root = Path(tmp)
            write_bundle('routing_fixture', root / 'bundle', project=PROJECT)
            with Database(root / 'bundle') as db, db.candidate() as candidate:
                candidate.route(seconds=5, expansions=1000000, predicates=20000000)
                baseline = review_iteration(candidate, root / 'baseline', 0, 'baseline', artifacts='check-only')
                self.assertTrue(baseline['accepted'], baseline.get('error'))
                self.assertTrue(baseline.get('review_evidence'))
                with patch('pcbdc.stages.export_kicad', side_effect=AssertionError('unneeded export')):
                    reused = review_iteration(
                        candidate, root / 'published', 1, 'final', previous=baseline, reuse_checked=True
                    )
                self.assertTrue(reused['accepted'], reused.get('error'))
                self.assertIn('review_reused_from', reused)
                self.assertEqual(reused['check']['board_sha256'], baseline['check']['board_sha256'])
                self.assertEqual(reused['check']['connectivity'], baseline['check']['connectivity'])
                self.assertEqual(reused['check']['requirements'], baseline['check']['requirements'])
                self.assertEqual(reused['check']['drc_s'], 0)
                self.assertTrue(reused['render']['pngs'])
                board = Path(baseline['checkpoint']).with_suffix('.kicad_pcb')
                variants = []
                bad = copy.deepcopy(baseline)
                bad['binding']['rules_sha256'] = 'changed'
                variants.append(bad)
                bad = copy.deepcopy(baseline)
                bad['check']['missing_connection_records'] += 1
                variants.append(bad)
                bad = copy.deepcopy(baseline)
                bad.pop('review_evidence')
                variants.append(bad)
                bad = copy.deepcopy(baseline)
                bad['accepted'] = False
                variants.append(bad)
                for i, previous in enumerate(variants):
                    with patch('pcbdc.stages.export_kicad', side_effect=RuntimeError('fresh check required')) as export:
                        row = review_iteration(
                            candidate,
                            root / f'fallback-{i}',
                            i + 2,
                            'fallback',
                            previous=previous,
                            reuse_checked=True,
                            artifacts='check-only',
                        )
                    export.assert_called_once()
                    self.assertNotIn('review_reused_from', row)
                for suffix in (
                    '.kicad_pcb',
                    '.kicad_pro',
                    '.rules.json',
                    '.drc.json',
                    '.connectivity.json',
                    '.review-evidence.json',
                ):
                    path = board.with_suffix(suffix)
                    raw = path.read_bytes()
                    path.write_bytes(raw + b' ')
                    try:
                        with patch(
                            'pcbdc.stages.export_kicad', side_effect=RuntimeError('fresh check required')
                        ) as export:
                            row = review_iteration(
                                candidate,
                                root / ('tamper' + suffix),
                                1,
                                'fallback',
                                previous=baseline,
                                reuse_checked=True,
                                artifacts='check-only',
                            )
                        export.assert_called_once()
                        self.assertNotIn('review_reused_from', row)
                    finally:
                        path.write_bytes(raw)
                with patch.dict(os.environ, {'PCBDC_CHECKER_CHANGED': '1'}):
                    with patch('pcbdc.stages.export_kicad', side_effect=RuntimeError('fresh check required')) as export:
                        review_iteration(
                            candidate,
                            root / 'context-change',
                            1,
                            'fallback',
                            previous=baseline,
                            reuse_checked=True,
                            artifacts='check-only',
                        )
                    export.assert_called_once()
                # A new process cannot adopt the old live-worker evidence.
                with patch('pcbdc.check._SESSION', 'different-session'):
                    with patch('pcbdc.stages.export_kicad', side_effect=RuntimeError('fresh check required')) as export:
                        review_iteration(
                            candidate,
                            root / 'session-change',
                            1,
                            'fallback',
                            previous=baseline,
                            reuse_checked=True,
                            artifacts='check-only',
                        )
                    export.assert_called_once()
                # Publication owns its files: deleting the predecessor cannot break it.
                shutil.rmtree(root / 'baseline')
                self.assertEqual(
                    file_digest(Path(reused['checkpoint']).with_suffix('.kicad_pcb')), reused['check']['board_sha256']
                )
                self.assertTrue(Path(reused['check']['raw_report']).exists())
                with patch('pcbdc.stages.export_kicad', side_effect=AssertionError('unneeded export')):
                    again = review_iteration(candidate, root / 'again', 2, 'final', previous=reused, reuse_checked=True)
                self.assertTrue(again['accepted'], again.get('error'))
                # Changed physical state gets a real independent check and cannot
                # borrow the complete parent's acceptance to hide new opens.
                with db.candidate() as unrouted:
                    changed = review_iteration(
                        unrouted,
                        root / 'changed',
                        3,
                        'changed',
                        previous=again,
                        reuse_checked=True,
                        artifacts='check-only',
                    )
                self.assertNotEqual(changed['physical_digest'], again['physical_digest'])
                self.assertNotIn('review_reused_from', changed)
                self.assertIn('check', changed, changed.get('error'))
                self.assertFalse(changed['accepted'])
                self.assertGreater(
                    changed['check']['missing_connection_records'], again['check']['missing_connection_records']
                )


if __name__ == '__main__':
    unittest.main()
