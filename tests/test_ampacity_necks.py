# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Ampacity audit: short necks are rated by conduction, long narrow traces by IPC-2221."""

import types
import unittest

from pcbdc import power_audit
from pcbdc.power_audit import ConductorGraph, ipc2221_current


class P:
    def __init__(self, x, y):
        self.x, self.y = x, y


class Track:
    def __init__(self, a, b, width_mm):
        self.a, self.b, self.w = P(*(round(v * 1e6) for v in a)), P(*(round(v * 1e6) for v in b)), round(width_mm * 1e6)

    def GetStart(self):
        return self.a

    def GetEnd(self):
        return self.b

    def GetWidth(self):
        return self.w

    def GetLayer(self):
        return 0


class Via:  # never instantiated: isinstance checks only
    pass


class Pad:
    pass


def graph(tracks):
    g = ConductorGraph.__new__(ConductorGraph)
    g.pcb = types.SimpleNamespace(PCB_VIA=Via, PCB_TRACK=Track, PAD=Pad)
    g.items = {i: t for i, t in enumerate(tracks)}
    g.thickness = [35e-6]
    g.layers = {0: 0}
    g.design = {'layers': [{'name': 'F.Cu'}]}
    g.rho = 1.72e-8
    g.plating = 18e-6
    return g


class AmpacityNecks(unittest.TestCase):
    RISE = 20

    def test_pin_stub_before_moderate_copper_is_a_neck(self):
        # pin stub 0.3 mm x 0.25 mm, then 3.5 mm of 0.49 mm, then a 1.2 mm trunk: the stub is not the limit.
        tracks = [Track((0, 0), (0.3, 0), 0.25)]
        x = 0.3
        for _ in range(7):
            tracks.append(Track((x, 0), (x + 0.5, 0), 0.49))
            x += 0.5
        tracks.append(Track((x, 0), (x + 5, 0), 1.2))
        g = graph(tracks)
        best = g.ampacity(list(g.items), self.RISE)
        long_stub = ipc2221_current(0.25e-3 * 35e-6, self.RISE, True)
        self.assertGreater(best['allowed_a'], long_stub)
        self.assertNotEqual(best['size_mm'], 0.25)

    def test_long_thin_trace_is_still_limiting(self):
        tracks = [Track((0, 0), (6, 0), 0.25), Track((6, 0), (11, 0), 1.2)]
        g = graph(tracks)
        best = g.ampacity(list(g.items), self.RISE)
        self.assertEqual(best['kind'], 'track')
        self.assertAlmostEqual(best['allowed_a'], ipc2221_current(0.25e-3 * 35e-6, self.RISE, True), places=6)


if __name__ == '__main__':
    unittest.main()
