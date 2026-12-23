# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.marks: which parts get a pad-1 mark, where the ring goes, and its fence."""

import unittest

from pcbdc.marks import Box, Part, fence, needs_mark, place, Size


def chip(n1='a', n2='b'):
    """(number, net, x, y, w, h) of an 0402-like chip and the roles of its circuit device."""
    return [('1', 'N1', -0.5, 0, 0.6, 0.6), ('2', 'N2', 0.5, 0, 0.6, 0.6)], {'1': n1, '2': n2}


SOT23 = [('1', 'G', -1.1, -0.95, 1.4, 0.6), ('2', 'S', -1.1, 0.95, 1.4, 0.6), ('3', 'D', 1.1, 0, 1.4, 0.6)]


class Needs(unittest.TestCase):
    def test_unordered_two_terminal_parts_need_none(self):
        pads, roles = chip()
        self.assertFalse(needs_mark(pads, roles)[0])

    def test_a_diode_or_a_part_without_a_model_needs_one(self):
        pads, roles = chip('a', 'k')
        self.assertTrue(needs_mark(pads, roles)[0])
        self.assertTrue(needs_mark(pads, None)[0])

    def test_asymmetric_copper_needs_one(self):
        self.assertTrue(needs_mark(SOT23, {'1': 'g', '2': 's', '3': 'd'})[0])

    def test_pads_with_the_same_number_or_net_make_a_turn_harmless(self):
        switch = [
            ('1', 'A', -3, -1.85, 1, 1),
            ('1', 'A', 3, -1.85, 1, 1),
            ('2', 'B', -3, 1.85, 1, 1),
            ('2', 'B', 3, 1.85, 1, 1),
        ]
        self.assertTrue(needs_mark(switch, None)[0])  # a half turn swaps rows A and B
        rows = [
            ('1', 'A', -3, -1.85, 1, 1),
            ('2', 'A', 3, -1.85, 1, 1),
            ('3', 'A', -3, 1.85, 1, 1),
            ('4', 'A', 3, 1.85, 1, 1),
        ]
        self.assertFalse(needs_mark(rows, None)[0])
        self.assertFalse(needs_mark([('1', 'X', 0, 0, 1, 1)], None)[0])


def sot23_at(x, y, ref='Q1'):
    pads = [(n, Box(x + px - w / 2, y + py - h / 2, x + px + w / 2, y + py + h / 2)) for n, _, px, py, w, h in SOT23]
    return Part(
        ref, pads, body=Box(x - 0.65, y - 1.45, x + 0.65, y + 1.45), courtyard=Box(x - 2.1, y - 1.7, x + 2.1, y + 1.7)
    )


class Place(unittest.TestCase):
    def test_the_ring_sits_beside_pad_one_outside_body_and_pads(self):
        part = sot23_at(10, 10)
        mark = place(part, [], Box(0, 0, 30, 30))
        self.assertIsNotNone(mark)
        x, y = mark.centre
        one = part.pad_one()
        self.assertLess(one.distance(x, y), 1.0)
        extent = mark.size.half + mark.size.width / 2
        square = Box(x - extent, y - extent, x + extent, y + extent)
        self.assertFalse(square.meets(part.body))
        for _, pad in part.pads:
            self.assertFalse(square.meets(pad.grown(0.15)))
        others = [p for n, p in part.pads if n != '1']
        self.assertTrue(all(one.distance(x, y) + 0.2 <= b.distance(x, y) for b in others))

    def test_a_neighbour_body_is_never_used_and_its_pads_are_further(self):
        part, neighbour = sot23_at(10, 10), sot23_at(10, 6.3, 'Q2')  # courtyards touch at y 8.0
        mark = place(part, [neighbour], Box(0, 0, 30, 30))
        x, y = mark.centre
        extent = mark.size.half + mark.size.width / 2
        self.assertFalse(Box(x - extent, y - extent, x + extent, y + extent).meets(neighbour.body))
        self.assertLess(part.pad_one().distance(x, y) + 0.2, min(b.distance(x, y) for _, b in neighbour.pads))

    def test_where_no_ring_fits_a_bracket_hugs_pad_one(self):
        part = sot23_at(10, 10)
        one = part.pad_one()
        # walls of foreign pads all round pad 1 leave only a thin gap beside its copper
        walls = [('9', Box(one.x0 - 1.6, one.y0 - 1.6, one.x1 + 1.6, one.y0 - 0.6)),
                 ('9', Box(one.x0 - 1.6, one.y0 - 1.6, one.x0 - 0.6, one.y1 + 1.6))]  # fmt: skip
        mark = place(part, [Part('X', walls)], Box(0, 0, 30, 30))
        self.assertIsNotNone(mark)
        self.assertEqual(mark.size.radius, 0.0)
        self.assertTrue(mark.fence)

    def test_no_room_gives_none(self):
        part = sot23_at(10, 10)
        wall = Part('X', [], body=Box(0, 0, 30, 30))
        self.assertIsNone(place(part, [wall], Box(0, 0, 30, 30)))


class Polarized(unittest.TestCase):
    def diode(self, x, y, cathode='2'):
        pads = [('1', Box(x - 1.45, y - 0.3, x - 0.85, y + 0.3)), ('2', Box(x + 0.85, y - 0.3, x + 1.45, y + 0.3))]
        return Part('D1', pads, body=Box(x - 0.9, y - 0.65, x + 0.9, y + 0.65), courtyard=Box(x - 1.7, y - 0.9, x + 1.7, y + 0.9),
                    extra=dict(cathode=cathode))  # fmt: skip

    def test_the_ring_sits_on_the_axis_beyond_the_cathode_with_a_bar(self):
        mark = place(self.diode(10, 10), [], Box(0, 0, 30, 30))
        x, y = mark.centre
        self.assertGreater(x, 11.45)  # beyond pad 2 (the cathode), on the axis
        self.assertAlmostEqual(y, 10.0, places=6)
        x0, y0, x1, y1 = mark.bar
        self.assertAlmostEqual(x0, x1)  # across the axis
        self.assertLess(abs(y1 - y0), 2 * mark.size.radius)  # inside the ring

    def test_off_axis_when_the_axis_is_blocked(self):
        wall = Part('X', [('1', Box(11.6, 9.0, 16.0, 11.0))])
        mark = place(self.diode(10, 10), [wall], Box(0, 0, 30, 30))
        self.assertIsNotNone(mark)
        self.assertNotAlmostEqual(mark.centre[1], 10.0, places=3)


class Fence(unittest.TestCase):
    def test_an_l_at_a_corner_and_three_sides_beside_an_edge(self):
        body = Box(0, 0, 4, 4)
        corner = fence(-1, -1, Size(), body)
        self.assertEqual(len(corner), 2)  # left and top: the sides away from the body
        side = fence(-1, 2, Size(), body)
        self.assertEqual(len(side), 3)  # left, top and bottom: open towards the body
        s = Size().half
        self.assertIn((-1 - s, 2 - s, -1 - s, 2 + s), side)


if __name__ == '__main__':
    unittest.main()
