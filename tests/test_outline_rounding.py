# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import math
import unittest

from pcbdc.physical import Outline, round_corners


def area(points):
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, points[1:] + points[:1]))) / 2


class OutlineRounding(unittest.TestCase):
    def test_rounded_rectangle(self):
        o = Outline(((0, 0), (10, 0), (10, 8), (0, 8)), corner_radius=2)
        o.to_dict()
        self.assertAlmostEqual(area(o.outer), 80 - (4 - math.pi) * 4, delta=0.1)
        arc = [p for p in o.outer if p[0] < 2 and p[1] < 2]
        self.assertTrue(arc and all(abs(math.dist(p, (2, 2)) - 2) < 1e-5 for p in arc))
        self.assertEqual(o.corner_radius, 0.0)  # rounded once; rebuilding from o.outer does not round again

    def test_per_vertex_radius_and_sharp_corners(self):
        o = Outline(((0, 0), (10, 0), (10, 10, 1), (5, 10), (5, 5, 1), (0, 5)))
        o.to_dict()
        self.assertIn((0.0, 0.0), o.outer)
        self.assertNotIn((10.0, 10.0), o.outer)
        self.assertNotIn((5.0, 5.0), o.outer)  # concave corner filleted too
        self.assertEqual(o.rounding[0]['vertices'], {2: 1.0, 4: 1.0})

    def test_cutout_radius(self):
        o = Outline(((0, 0), (10, 0), (10, 10), (0, 10)), (((2, 2), (4, 2), (4, 4), (2, 4)),), cutout_radius=0.5)
        o.to_dict()
        self.assertEqual(o.outer, ((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)))
        self.assertGreater(len(o.cutouts[0]), 4)

    def test_radius_too_large(self):
        with self.assertRaises(ValueError):
            Outline(((0, 0, 6), (10, 0, 6), (10, 8), (0, 8)))

    def test_tolerance(self):
        coarse, fine = (
            round_corners(((0, 0), (10, 0), (10, 10), (0, 10)), 3, 0.1),
            round_corners(((0, 0), (10, 0), (10, 10), (0, 10)), 3, 0.001),
        )
        self.assertLess(len(coarse), len(fine))


if __name__ == '__main__':
    unittest.main()
