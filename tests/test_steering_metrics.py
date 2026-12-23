# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Measured geometry, completed-net selection, missing data and blocker scope."""

import unittest
from types import SimpleNamespace as NS

from pcbdc.stages import MetricCollector


class MetricContracts(unittest.TestCase):
    def fixture(self):
        design = dict(
            relationships=[dict(a=dict(pads=[0]), b=dict(pads=[1]), target_nm=2, weight=1)],
            pads=[dict(net=0), dict(net=0), dict(net=1), dict(net=1), dict(net=2), dict(net=2)],
            nets=[dict(name='closed'), dict(name='open'), dict(name='plane')],
            planes=[dict(net=2)],
        )
        pads = [NS(x=0, y=0), NS(x=3, y=4), NS(x=0, y=0), NS(x=2, y=0), NS(x=0, y=0), NS(x=4, y=0)]
        copper = [NS(x1=0, y1=0, x2=10, y2=0, net=i, drill_nm=0) for i in range(3)]
        c = NS(pads=lambda: pads, copper=lambda: copper)
        return MetricCollector(design), c

    def test_pad_partner_stretch_and_missing_coarse_data(self):
        metrics, c = self.fixture()
        metrics.placement(c, {})
        self.assertEqual(metrics.values['relationship_excess']['value'], 1.5)
        self.assertIsNone(metrics.values['coarse_overflow_per_pad']['value'])
        self.assertEqual(metrics.values['coarse_overflow_per_pad']['support'], 0)

    def test_only_uncovered_nonplane_pins_count_blockers(self):
        metrics, _ = self.fixture()
        metrics.access(
            dict(
                diagnosis=dict(
                    terminals=[
                        dict(
                            kind='uncovered',
                            pad=0,
                            plane=-1,
                            selected=-1,
                            own_package_pad_rejections=3,
                            neighbor_pad_rejections=0,
                            alternative_count=2,
                        ),
                        dict(
                            kind='proposed-channel',
                            pad=1,
                            plane=-1,
                            selected=0,
                            own_package_pad_rejections=99,
                            neighbor_pad_rejections=9,
                            alternative_count=5,
                        ),
                        dict(
                            kind='uncovered',
                            pad=2,
                            plane=1,
                            selected=-1,
                            own_package_pad_rejections=99,
                            neighbor_pad_rejections=9,
                        ),
                    ]
                )
            )
        )
        self.assertEqual(metrics.values['own_package_blocked']['value'], 1)
        self.assertEqual(metrics.values['neighbor_blocked']['value'], 0)
        self.assertEqual(metrics.values['selection_conflicts']['value'], 1)

    def test_partial_nets_and_planes_excluded_from_route_stretch(self):
        metrics, c = self.fixture()
        result = metrics.final(
            c,
            dict(
                check=dict(
                    missing_connection_records=1,
                    connectivity=dict(
                        groups=[
                            dict(net=0, pads=[0, 1]),
                            dict(net=1, pads=[2]),
                            dict(net=1, pads=[3]),
                            dict(net=2, pads=[4, 5]),
                        ]
                    ),
                )
            ),
        )
        self.assertEqual(result['completed_route_stretch']['value'], 2)
        self.assertEqual(result['completed_route_stretch']['support'], 1)
        self.assertEqual(result['residual_nets']['value'], ['open'])
