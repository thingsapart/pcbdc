# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Geometry of the saved-board copper audits (audits.py), without pcbnew."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python/pcbdc'))
from audits import (  # noqa: E402
    audit_reference_continuity,
    pair_metrics,
    reference_profile,
    uncovered_length,
    width_fraction,
)
from power_audit import ipc2221_current, ipc2221_rise  # noqa: E402

MM = 1_000_000


def seg(x1, y1, x2, y2, width=0.25, layer=0):
    return (x1 * MM, y1 * MM, x2 * MM, y2 * MM, round(width * MM), layer)


class CopperAudits(unittest.TestCase):
    def test_width_fraction(self):
        fraction, total, wide = width_fraction([seg(0, 0, 10, 0, 1.0), seg(10, 0, 15, 0, 0.25)], MM)
        self.assertAlmostEqual(fraction, 10 / 15)
        self.assertEqual((total, wide), (15 * MM, 10 * MM))
        self.assertEqual(width_fraction([], MM)[0], None)

    def test_pair_metrics(self):
        a = [seg(0, 0, 10, 0, 0.15), seg(10, 0, 10, 4, 0.15)]  # 14 mm, last 4 mm leaves the pair
        b = [seg(0, 0.3, 10, 0.3, 0.15), seg(10, 0.3, 12, 0.3, 0.15)]  # 12 mm
        m = pair_metrics(a, b, round(0.15 * MM))
        self.assertAlmostEqual(m['skew_nm'], 2 * MM)
        self.assertAlmostEqual(m['uncoupled_a_nm'], 4 * MM)
        self.assertAlmostEqual(m['uncoupled_b_nm'], 2 * MM, delta=MM / 10)
        self.assertAlmostEqual(m['median_edge_gap_nm'], 0.15 * MM, delta=MM / 1000)
        far = pair_metrics(a, [seg(0, 5, 10, 5, 0.15)], round(0.15 * MM))
        self.assertAlmostEqual(far['uncoupled_a_nm'], 14 * MM)
        other_layer = pair_metrics(a[:1], [seg(0, 0.3, 10, 0.3, 0.15, layer=1)], round(0.15 * MM))
        self.assertAlmostEqual(other_layer['uncoupled_a_nm'], 10 * MM)

    def test_ipc2221(self):
        area = 0.25e-3 * 35e-6  # 0.25 mm track, 1 oz copper
        self.assertAlmostEqual(ipc2221_current(area, 20, True), 1.19, places=2)
        self.assertAlmostEqual(ipc2221_current(area, 20, False), 1.19 / 2, places=2)  # internal: half
        self.assertAlmostEqual(ipc2221_rise(ipc2221_current(area, 20, True), area, True), 20, places=6)
        self.assertEqual(ipc2221_rise(0, area, True), 0)

    def test_uncovered_length(self):
        segments = [seg(0, 0, 10, 0)]
        self.assertAlmostEqual(uncovered_length(segments, lambda layer, x, y: x < 6 * MM), 4 * MM, delta=MM / 5)
        self.assertEqual(uncovered_length(segments, lambda layer, x, y: True), 0)
        self.assertIsNone(uncovered_length(segments, lambda layer, x, y: None))

    def test_reference_profile(self):
        # Two segments meeting at x = 10 mm on layer 3, one on layer 0. Uncovered from 8 to 13 mm on layer 3:
        # one stretch of about 5 mm across the joint; layer 0 is covered.
        segments = [(0, 0, 10 * MM, 0, 150000, 3), (10 * MM, 0, 20 * MM, 0, 150000, 3), (0, MM, 4 * MM, MM, 150000, 0)]
        total, longest, by_layer = reference_profile(
            segments, lambda layer, x, y: layer == 0 or not 8 * MM <= x <= 13 * MM
        )
        self.assertAlmostEqual(total, 5 * MM, delta=MM / 4)
        self.assertAlmostEqual(longest, 5 * MM, delta=MM / 4)
        self.assertEqual(by_layer, {3: 20 * MM, 0: 4 * MM})
        # Two separate gaps: the longest stretch is the larger one, the total their sum.
        total, longest, _ = reference_profile(
            segments[:2], lambda layer, x, y: not (2 * MM <= x <= 3 * MM or 15 * MM <= x <= 18 * MM)
        )
        self.assertAlmostEqual(total, 4 * MM, delta=MM / 3)
        self.assertAlmostEqual(longest, 3 * MM, delta=MM / 4)
        self.assertEqual(reference_profile(segments, lambda layer, x, y: None)[:2], (None, None))
        where = []
        reference_profile(
            segments[:2], lambda layer, x, y: not (2 * MM <= x <= 3 * MM or 15 * MM <= x <= 18 * MM), stretches=where
        )
        self.assertEqual([r['layer'] for r in where], [3, 3])
        self.assertGreater(where[0]['length_nm'], where[1]['length_nm'])
        self.assertTrue(
            14.8 * MM <= where[0]['box_nm'][0] <= 15.2 * MM and 17.8 * MM <= where[0]['box_nm'][2] <= 18.2 * MM
        )

    def test_own_holes_excluded(self):
        # 10 mm track on layer 3, plane missing from 0 to 0.5 mm (its own via's hole) and from 6 to 8 mm.
        import json

        design = dict(
            intent_json=json.dumps(dict(reference_continuity=[dict(id='r', nets=['A'], max_uncovered_nm=3 * MM)]))
        )
        tracks = {'A': [(0, 0, 10 * MM, 0, 150000, 3)]}
        covered = lambda layer, x, y: not (x <= MM / 2 or 6 * MM <= x <= 8 * MM)
        plain = audit_reference_continuity(design, tracks, covered, [None] * 4)[0]
        holes = audit_reference_continuity(design, tracks, covered, [None] * 4, {'A': [(0, 0, 600000)]})[0]
        self.assertAlmostEqual(plain['uncovered_nm']['A'], 2.5 * MM, delta=MM / 4)
        self.assertAlmostEqual(holes['uncovered_nm']['A'], 2 * MM, delta=MM / 4)
        self.assertAlmostEqual(holes['uncovered_raw_nm']['A'], 2.5 * MM, delta=MM / 4)
        self.assertEqual(len(holes['uncovered_stretches']['A']), 1)


if __name__ == '__main__':
    unittest.main()
