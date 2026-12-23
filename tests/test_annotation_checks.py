# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Compile-time verdicts for netlist-only checked annotations (annotations.py)."""

import unittest

from pcbdc.annotations import findings, parse_ohms
from pcbdc.board import At, DesignError, Pin
from tests.test_power_annotations import annotate, board, pins


def checked(extra=lambda b, n: None, **tolerance):
    b, n = board()
    annotate(b)
    b.part('R2', '10k', 'X:R', pins('1', '2'), At(24, 1), 'p').pins(**{'1': n['EN'], '2': n['GND']})
    b.part('R3', '22k', 'X:R', pins('1', '2'), At(26, 1), 'p').pins(**{'1': n['EN'], '2': n['GND']})
    extra(b, n)
    rows = {r['id']: r for r in findings(b, b.power_tree())}
    return b, rows


class AnnotationChecks(unittest.TestCase):
    def test_parse_ohms(self):
        self.assertEqual(
            [parse_ohms(v) for v in ('22k', '4R7', '0R', '1M', '240R', '100nF', '2.2k', 'usb')],
            [22000.0, 4.7, 0.0, 1e6, 240.0, None, 2200.0, None],
        )

    def test_capacity_margin(self):
        _, rows = checked(
            lambda b, n: (b.power_capacity_margin(40, reason='t'), b.power_capacity_margin(60, id='tight', reason='t'))
        )
        self.assertEqual(rows['source-capacity']['status'], 'pass')
        self.assertEqual(rows['tight']['status'], 'fail')
        self.assertEqual(rows['tight']['evidence']['cases'][0]['tree'], 'usb')

    def test_capacity_margin_respects_a_converter_input_limit(self):
        def limited(b, n):
            b.intent['power']['converters'][1]['input_limit_a'] = 0.5  # the buck (U1) draws at most 0.5 A
            b.power_capacity_margin(60, id='tight', reason='t')

        _, rows = checked(limited)
        self.assertEqual(rows['tight']['status'], 'pass')  # 0.5 A of 3 A, whatever the loads ask for
        self.assertEqual(max(c['demand_a'] for c in rows['tight']['evidence']['cases'] if c['tree'] == 'usb'), 0.5)

    def test_pulled(self):
        _, rows = checked(
            lambda b, n: (
                b.pulled('U2.3', 'down', reason='t'),
                b.pulled('U2.3', 'up', reason='t'),
                b.pulled('U2.3', 'down', id='small', max_ohm=5000, reason='t'),
            )
        )
        self.assertEqual(rows['pulled-down:U2.3']['status'], 'pass')
        self.assertEqual({r['ref'] for r in rows['pulled-down:U2.3']['evidence']['resistors']}, {'R2', 'R3'})
        self.assertEqual(rows['pulled-up:U2.3']['status'], 'fail')  # R1's value 'pullup' is not a resistance
        self.assertEqual(rows['small']['status'], 'fail')

    def test_limit_resistor(self):
        _, rows = checked(
            lambda b, n: (
                b.limit_resistor('R3', lambda r: 25500 / r, load='J2.1', reason='t'),
                b.limit_resistor('R3', lambda r: 25500 / r, load='J2.1', tolerance=0.2, id='loose', reason='t'),
                b.limit_resistor('R2', lambda r: 1e4 / r, amps=1.0, id='amps', reason='t'),
            )
        )
        self.assertEqual(
            (rows['limit:R3']['status'], rows['loose']['status'], rows['amps']['status']), ('fail', 'pass', 'pass')
        )
        self.assertAlmostEqual(rows['limit:R3']['evidence']['computed_a'], 25500 / 22000)
        with self.assertRaises(DesignError):
            board()[0].limit_resistor('C1', lambda r: r, amps=1, reason='t')

    def test_rated_and_dissipation(self):
        _, rows = checked(
            lambda b, n: (
                b.rated('M1.5V', minimum_v=4.8, maximum_v=5.5, reason='t'),
                b.rated('M1.3V3', minimum_v=3.4, maximum_v=5, reason='t'),
                b.rated('R1.1', minimum_v=3, maximum_v=3.6, id='net-voltage', reason='t'),
                b.dissipation('U3', theta_ja_c_per_w=250, max_c=125, reason='t'),
                b.dissipation('U3', theta_ja_c_per_w=250, max_c=150, id='cool', reason='t'),
            )
        )
        self.assertEqual(
            (rows['rated:M1.5V']['status'], rows['rated:M1.3V3']['status'], rows['net-voltage']['status']),
            ('pass', 'fail', 'pass'),
        )
        worst = max(rows['dissipation:U3']['evidence']['cases'], key=lambda c: c['junction_c'])
        self.assertAlmostEqual(
            worst['loss_w'], round(0.2 * 3.3 * (5.1 / 3.3 - 1), 3)
        )  # linear LDO: (Vin-Vout)*Iout at the rated peak
        self.assertEqual((rows['dissipation:U3']['status'], rows['cool']['status']), ('fail', 'pass'))

    def test_tolerance_sources_and_ids(self):
        b, _ = board()
        annotate(b)
        b.load_tolerance('J2.1', max_drop_v=0.1, reason='t', sources=('usb',))
        self.assertEqual(b.intent['load_tolerances'][-1]['sources'], ['usb'])
        b.pulled('U2.3', 'down', reason='t')
        with self.assertRaises(DesignError):
            b.pulled('U2.3', 'down', reason='t')  # duplicate requirement id


if __name__ == '__main__':
    unittest.main()
