# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Power audit: filled zone copper bounds a path as straight strips wholly inside the fill."""

import types
import unittest

from pcbdc.power_audit import ConductorGraph, PourStrip, ipc2221_current, strip_inside

MM = 1e6


def square(x1, y1, x2, y2):
    return [(x1 * MM, y1 * MM), (x2 * MM, y1 * MM), (x2 * MM, y2 * MM), (x1 * MM, y2 * MM)]


class Pad:
    def __init__(self, net=5):
        self.net = net

    def GetNetCode(self):
        return self.net


class Via:  # isinstance target only
    pass


class Track:
    pass


def graph():
    g = ConductorGraph.__new__(ConductorGraph)
    g.pcb = types.SimpleNamespace(PCB_VIA=Via, PCB_TRACK=Track, PAD=Pad)
    g.items = {'a': Pad(), 'b': Pad()}
    g.pins = {('U1', '1'): ['a'], ('U2', '1'): ['b']}
    g.adjacency = {'a': [], 'b': []}
    g.resistance = {'a': 0.0, 'b': 0.0}
    g.terminal = {'a': 0.0, 'b': 0.0}
    g.neck = {}
    g.cache = {}
    g.layers = {31: 1}
    g.thickness = [35e-6, 35e-6]
    g.design = {'layers': [{'name': 'F.Cu'}, {'name': 'B.Cu'}]}
    g.rho = 1.72e-8
    return g


class PourStrips(unittest.TestCase):
    def test_strip_containment_is_exact(self):
        fill = [(square(0, 0, 20, 10), [])]
        self.assertTrue(strip_inside(fill, (2 * MM, 5 * MM), (18 * MM, 5 * MM), 3 * MM))
        self.assertFalse(strip_inside(fill, (2 * MM, 1 * MM), (18 * MM, 1 * MM), 3 * MM))  # pokes out of the edge
        holed = [(square(0, 0, 20, 10), [square(9, 4, 11, 6)])]  # a foreign track's knockout
        self.assertFalse(strip_inside(holed, (2 * MM, 5 * MM), (18 * MM, 5 * MM), 0.5 * MM))
        self.assertTrue(strip_inside(holed, (2 * MM, 8 * MM), (18 * MM, 8 * MM), 2 * MM))
        split = [(square(0, 0, 9, 10), []), (square(10, 0, 20, 10), [])]  # cut into islands
        self.assertFalse(strip_inside(split, (2 * MM, 5 * MM), (18 * MM, 5 * MM), 0.5 * MM))

    def test_pour_connects_contacts_with_a_strip_bound(self):
        g = graph()
        self.assertEqual(
            g.path({'ref': 'U1', 'pin': '1'}, {'ref': 'U2', 'pin': '1'}, ['B.Cu'])['status'], 'no-explicit-path'
        )
        g.cache = {}
        g.add_pour_strips(
            5,
            31,
            [(square(0, 0, 20, 10), [square(9, 5.2, 11, 7)])],
            [('a', (2 * MM, 4 * MM)), ('b', (18 * MM, 4 * MM))],
        )
        found = g.path({'ref': 'U1', 'pin': '1'}, {'ref': 'U2', 'pin': '1'}, ['B.Cu'])
        self.assertEqual(found['status'], 'path-bound')
        # The 3 mm strip would touch the hole; 2 mm fits: rho L / (w t) over 16 mm.
        self.assertAlmostEqual(found['resistance_ohm'], 1.72e-8 * 16e-3 / (2e-3 * 35e-6))
        strip = g.items[found['objects'][1]]
        self.assertIsInstance(strip, PourStrip)
        limit = g.ampacity(found['objects'], 20)
        self.assertEqual(limit['kind'], 'pour')
        self.assertAlmostEqual(limit['allowed_a'], ipc2221_current(2e-3 * 35e-6, 20, True))


if __name__ == '__main__':
    unittest.main()
