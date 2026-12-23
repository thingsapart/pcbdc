# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real native/KiCad contracts for rejecting no-ops and selecting diagnostics."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcbdc.project import digest
from pcbdc.compiler import write_bundle
from pcbdc.engine import Database
from pcbdc.stages import review_iteration
from pcbdc.views import render_coordinated
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]


@requires('flatc', 'native', 'kicad')
class ReviewPerformanceContracts(unittest.TestCase):
    def test_noop_rejection_never_creates_a_certificate(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-review-') as tmp:
            root = Path(tmp)
            write_bundle('routing_fixture', root / 'bundle', project=ROOT / 'tests/project')
            with Database(root / 'bundle') as db, db.candidate() as candidate:
                candidate.route(seconds=1, predicates=1)
                baseline = review_iteration(candidate, root / 'baseline', 0, 'baseline')
                self.assertTrue(baseline['accepted'], baseline.get('error'))
                with db.candidate(baseline['checkpoint']) as restored:
                    with patch('pcbdc.stages.export_kicad', side_effect=AssertionError('unneeded export')):
                        row = review_iteration(
                            restored, root / 'noop', 1, 'noop', previous=baseline, require_progress=True
                        )
                    self.assertFalse(row['accepted'])
                    self.assertIn('review_skipped', row)
                    self.assertNotIn('check', row)
                    self.assertEqual(row['unchanged_from']['board_sha256'], baseline['check']['board_sha256'])
                    self.assertTrue(Path(row['checkpoint']).is_file())
                    self.assertTrue(row['render']['pngs'])
                    # A diagnostic recheck must still execute the real checker.
                    control = review_iteration(
                        restored,
                        root / 'control',
                        2,
                        'control',
                        previous=baseline,
                        require_progress=True,
                        reject_unchanged=False,
                    )
                    self.assertFalse(control['accepted'])
                    self.assertNotIn('review_skipped', control)
                    self.assertEqual(
                        control['check']['missing_connection_records'], baseline['check']['missing_connection_records']
                    )
                    # Altered or incomplete evidence cannot authorize the shortcut.
                    variants = []
                    bad = copy.deepcopy(baseline)
                    bad['binding']['rules_sha256'] = 'different'
                    variants.append(bad)
                    bad = copy.deepcopy(baseline)
                    bad['accepted'] = False
                    variants.append(bad)
                    bad = copy.deepcopy(baseline)
                    bad['check']['physical_digest'] = 'different'
                    variants.append(bad)
                    for i, previous in enumerate(variants):
                        with patch('pcbdc.stages.export_kicad', side_effect=RuntimeError('checker reached')) as export:
                            fallback = review_iteration(
                                restored,
                                root / f'fallback-{i}',
                                i + 3,
                                'fallback',
                                previous=previous,
                                require_progress=True,
                                artifacts='check-only',
                            )
                        export.assert_called_once()
                        self.assertNotIn('review_skipped', fallback)
                # Changed copper must go through independent acceptance.
                candidate.route(seconds=5, expansions=1000000, predicates=20000000)
                changed = review_iteration(
                    candidate, root / 'changed', 7, 'changed', previous=baseline, require_progress=True
                )
                self.assertNotEqual(changed['physical_digest'], baseline['physical_digest'])
                self.assertNotIn('review_skipped', changed)
                self.assertTrue(changed['accepted'], changed.get('selection_reasons', changed.get('error')))
                self.assertEqual(changed['check']['missing_connection_records'], 0)

    def test_final_diagnostics_preserve_complete_allocation(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-views-') as tmp:
            root = Path(tmp)
            write_bundle('bundle_fixture', root / 'bundle', project=ROOT / 'tests/project')
            with Database(root / 'bundle') as db, db.candidate() as candidate:
                candidate.global_plan(planner='coordinated', grid_nm=200000, seconds=5, iterations=4, seed=1)
                data = candidate.global_guides()
                before = digest(data)
                full = render_coordinated(candidate, data, root / 'full')
                final = render_coordinated(candidate, data, root / 'final', final_only=True)
                self.assertEqual(digest(data), before)
                self.assertEqual(final['allocation_sha256'], full['allocation_sha256'])
                self.assertEqual(final['rendered_iterations'], [data['coordination']['iterations'][-1]['iteration']])
                self.assertEqual(len(full['pngs']), len(final['pngs']) * len(data['coordination']['iterations']))
                for name, sha in final['png_sha256'].items():
                    self.assertEqual(sha, full['png_sha256'][name])


if __name__ == '__main__':
    unittest.main()
