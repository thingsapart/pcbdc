# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import tempfile
import unittest
from pathlib import Path

from pcbdc.compiler import write_bundle
from pcbdc.engine import Candidate, Database, checked
from pcbdc.stages import review_iteration
from tests.support import requires


class FanoutScaleContracts(unittest.TestCase):
    def test_invalid_multipliers_fail_before_native_execution(self):
        candidate = object.__new__(Candidate)
        for value in (True, False, 0, -1, 0.49, 3.01, float('nan'), float('inf'), '1'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                candidate.package_access_realize(fanout_distance_multiplier=value)

    @requires('flatc', 'native', 'kicad')
    def test_native_control_scaling_persistence_and_independent_check(self):
        project = Path(__file__).resolve().parent / 'project'
        with tempfile.TemporaryDirectory(prefix='pcbdc-fanout-scale-') as tmp:
            root = Path(tmp)
            write_bundle('access_fixture', root / 'bundle', project=project)
            with Database(root / 'bundle') as db, db.candidate() as initial:
                initial.route(seconds=1, predicates=1)
                baseline = review_iteration(initial, root / 'baseline', 0, 'baseline')
                self.assertTrue(baseline['accepted'], baseline.get('error'))
                initial.protect_checked_connectivity(
                    baseline['check']['connectivity'],
                    physical_digest=baseline['physical_digest'],
                    board_sha256=baseline['check']['board_sha256'],
                )
                options = dict(seconds=10, trial_conflict_nodes=4, plane_taps_first=True)
                with initial.fork() as old, initial.fork() as explicit, initial.fork() as larger:
                    control = old.package_access_realize(**options)
                    # Exercise the additive native ABI at multiplier 1 as well as
                    # Python's multiplier-1 compatibility path.
                    same = json.loads(
                        checked(
                            explicit.lib,
                            explicit.lib.pcbdc_package_access_realize_scaled(explicit._pointer, 10, 4, 1, 1.0),
                        )
                    )
                    for terminal in control['diagnosis']['terminals']:
                        failures = [
                            f
                            for f in terminal['failed_alternatives']
                            if f['kind'] == 'pad' and 0 <= f['object'] < len(db.design['pads'])
                        ]
                        owner = db.design['pads'][terminal['pad']]['component']
                        own = sum(db.design['pads'][f['object']]['component'] == owner for f in failures)
                        self.assertEqual(terminal['own_package_pad_rejections'], own)
                        self.assertEqual(terminal['neighbor_pad_rejections'], len(failures) - own)
                    self.assertEqual(old.report()['physical_digest'], explicit.report()['physical_digest'])
                    self.assertEqual(
                        [x.dictionary() for x in old.copper()], [x.dictionary() for x in explicit.copper()]
                    )
                    scaled = larger.package_access_realize(**options, fanout_distance_multiplier=1.5)
                    self.assertEqual(scaled['diagnosis']['fanout_distance_multiplier'], 1.5)
                    self.assertTrue(scaled['diagnosis']['enumeration_complete'])

                    def geometry(report):
                        return sorted(
                            {
                                tuple(sorted(m.items()))
                                for t in report['diagnosis']['terminals']
                                for a in t['alternatives']
                                for m in a.get('copper', [])
                            }
                        )

                    self.assertNotEqual(geometry(control), geometry(scaled))
                    check = review_iteration(larger, root / 'checked', 1, 'scaled-access', previous=baseline)
                    self.assertTrue(check['accepted'], check.get('selection_reasons', check.get('error')))
                    self.assertEqual(check['check']['physical_errors'], 0)
                    saved = root / 'scaled.pcst'
                    larger.save(saved)
                    with db.candidate(saved) as restored:
                        self.assertEqual(
                            [x.dictionary() for x in larger.copper()], [x.dictionary() for x in restored.copper()]
                        )
                        self.assertEqual(
                            larger.report()['package_access']['digest'], restored.report()['package_access']['digest']
                        )


if __name__ == '__main__':
    unittest.main()
