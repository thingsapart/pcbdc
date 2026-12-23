# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Trace impedance from the cross-section (pcbdc.transmission) and the impedance annotation: the formulas against
published values, their validity ranges, the inverse, the compile-time verdict and the saved-board audit on canned
tracks. Nothing here needs KiCad or a simulator."""

import json
import math
import unittest

from pcbdc import Board, Fabrication, Outline, Stackup
from pcbdc.annotations import findings
from pcbdc.audits import audit_impedances
from pcbdc.board import DesignError
from pcbdc.transmission import (
    _k_ratio,
    coupled_microstrip,
    coupled_stripline,
    cross_section,
    line_on,
    microstrip,
    stack_of,
    stripline,
    width_for,
)

MM = 1_000_000
# A common 1.6 mm four-layer build: 1 oz outer, 0.5 oz inner copper, 0.21 mm prepreg, 1.065 mm core.
FOUR = dict(copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2104, 1.065, 0.2104), dielectric_er=(4.05, 4.6, 4.05))


class Formulas(unittest.TestCase):
    def test_microstrip_against_pozar(self):
        # D. M. Pozar, "Microwave Engineering", 4th ed., Example 3.7: a 50 ohm microstrip on d = 0.127 cm,
        # er = 2.20 has W/d = 3.081 and er_eff = 1.87 (Pozar's design formulas, about 1 % from exact).
        line = microstrip(3.081 * 1.27, h=1.27, t=0.0, er=2.2)
        self.assertAlmostEqual(line.z0, 50.0, delta=0.5)
        self.assertAlmostEqual(line.er_eff, 1.87, delta=0.02)
        self.assertTrue(line.low <= line.z0 <= line.high)

    def test_stripline_against_pozar_and_cohn(self):
        # Pozar Example 3.5: a 50 ohm stripline with b = 0.32 cm and er = 2.20 has W = 0.266 cm (zero thickness).
        line = stripline(2.66, h1=1.6, h2=1.6, t=0.0, er=2.2)
        self.assertAlmostEqual(line.z0, 50.0, delta=0.6)
        # Cohn 1954, exact for t = 0: Z0 = 30 pi / sqrt(er) K(k) / K(k'), k = sech(pi W / 2b).
        exact = 30 * math.pi / math.sqrt(2.2) / _k_ratio(1 / math.cosh(math.pi * 2.66 / 6.4))
        self.assertAlmostEqual(line.z0, exact, delta=exact * 0.005)

    def test_coupled_microstrip_against_kirschning_jansen(self):
        # wcalc's coupled microstrip (Kirschning and Jansen 1984, stated within 0.6 %), as quoted by the rfnetwork
        # coupled-microstrip example: w = h = 0.03, s = 0.005, er = 3.66, zero thickness: even 101.85, odd 45.09 ohm.
        line = coupled_microstrip(0.03, s=0.005, h=0.03, t=0.0, er=3.66)
        z_odd, z_even = line.modes[:2]
        self.assertAlmostEqual(z_even, 101.85, delta=101.85 * 0.01)
        self.assertAlmostEqual(z_odd, 45.09, delta=45.09 * 0.04)  # Garg-Bahl's odd mode, within its stated 4 %
        self.assertAlmostEqual(line.z0, 2 * z_odd)

    def test_coupled_lines_become_single_lines_far_apart(self):
        single = 30 * math.pi / math.sqrt(2.2) / _k_ratio(1 / math.cosh(math.pi * 2.66 / 6.4))  # Cohn's single line
        z_odd, z_even = coupled_stripline(2.66, 40.0, 1.6, 1.6, 0.0, 2.2).modes[:2]
        self.assertAlmostEqual(z_odd, single, places=3)
        self.assertAlmostEqual(z_even, single, places=3)
        far = coupled_microstrip(0.2, s=0.4, h=0.2, t=0.0, er=4.4)  # s/h = 2, the edge of its range
        self.assertAlmostEqual((far.modes[0] + far.modes[1]) / 2, microstrip(0.2, 0.2, 0.0, 4.4).z0, delta=2.5)

    def test_offset_stripline_meets_the_symmetric_one(self):
        nearly = stripline(0.2, 0.3, 0.32, 0.0175, 4.2)  # just past the 2 % of the symmetric form
        self.assertIn('offset', nearly.model)
        self.assertAlmostEqual(nearly.z0, stripline(0.2, 0.3, 0.31, 0.0175, 4.2).z0, delta=0.5)
        offset = stripline(0.2, 0.2, 0.6, 0.0175, 4.2)
        self.assertIn('offset', offset.model)
        self.assertLess(offset.z0, stripline(0.2, 0.6, 0.6, 0.0175, 4.2).z0)  # a nearer plane lowers it

    def test_outside_validity_gives_no_number(self):
        for line in (
            microstrip(0.001, h=1.0, t=0, er=4.4),  # w/h below 0.01
            microstrip(1.0, h=0.1, t=0.06, er=4.4),  # t/h above 0.5
            coupled_microstrip(1.0, s=0.15, h=0.2, t=0, er=4.4),  # w/h above 2
            stripline(0.2, 0.01, 0.6, 0.0175, 4.2),  # the nearer plane less than a tenth as far
        ):
            self.assertFalse(line.valid)
            self.assertTrue(math.isnan(line.z0))
            self.assertTrue(line.reason)

    def test_line_parameters(self):
        line = microstrip(0.35, 0.2, 0.035, 4.4)
        self.assertAlmostEqual(line.henries_per_m * line.farads_per_m, line.er_eff / 299792458.0**2)
        self.assertAlmostEqual(math.sqrt(line.henries_per_m / line.farads_per_m), line.z0)

    def test_mask_is_bounded_not_guessed(self):
        bare = microstrip(0.35, 0.2, 0.035, 4.4)
        masked = microstrip(0.35, 0.2, 0.035, 4.4, mask=(0.015, 3.8))
        self.assertAlmostEqual(masked.high, bare.z0 * 1.01)
        self.assertLess(masked.low, bare.z0 * 0.92)  # the bound: mask filling the whole space above
        self.assertIn('bounded', masked.notes[0])


class CrossSection(unittest.TestCase):
    def setUp(self):
        self.stack = stack_of(Stackup(4, **FOUR).to_dict())

    def test_kinds(self):
        self.assertEqual(cross_section(self.stack, 0, None, 1)['kind'], 'microstrip')
        self.assertAlmostEqual(cross_section(self.stack, 0, None, 1)['h'], 0.2104)
        inner = cross_section(self.stack, 2, 1, 3)
        self.assertEqual(inner['kind'], 'stripline')
        self.assertIsNone(cross_section(self.stack, 2, 1, None)['kind'])  # an embedded microstrip: not modelled
        self.assertIsNone(cross_section(self.stack, 0, None, None)['kind'])

    def test_missing_permittivity_names_the_field(self):
        stack = stack_of(Stackup(4, copper_oz=FOUR['copper_oz'], dielectric_mm=FOUR['dielectric_mm']).to_dict())
        line = line_on(stack, 0, None, 1, 0.3)
        self.assertFalse(line.valid)
        self.assertIn('dielectric_er', line.reason)
        # The exact argument, a typical value as an example, and that it is the board house's to confirm.
        self.assertIn('set Stackup(dielectric_er=(...))', line.reason)
        self.assertIn('for example dielectric_er=(4.4, 4.4, 4.4)', line.reason)
        self.assertIn("confirm it with the board house's laminate data", line.reason)
        from pcbdc.sim.extract import stack_problem

        self.assertEqual(stack_problem(stack), line.reason)  # pcbdc sim --layout says the same
        bare = stack_of(Stackup(4).to_dict())
        self.assertIn('set Stackup(dielectric_mm=(...)), 3 from the top', line_on(bare, 0, None, 1, 0.3).reason)
        masked = stack_of(
            Stackup(4, dielectric_mm=FOUR['dielectric_mm'], dielectric_er=(4.4,) * 3, mask_mm=0.015).to_dict()
        )
        self.assertIn('set Stackup(mask_er=...)', line_on(masked, 0, None, 1, 0.3).reason)

    def test_inverse(self):
        width = width_for(50, self.stack, 0, None, 1, low=0.1)
        self.assertAlmostEqual(line_on(self.stack, 0, None, 1, width).z0, 50, delta=0.01)
        width = width_for(90, self.stack, 0, None, 1, gap=0.15, low=0.1)
        self.assertAlmostEqual(line_on(self.stack, 0, None, 1, width, 0.15).z0, 90, delta=0.01)
        self.assertIsNone(width_for(500, self.stack, 0, None, 1, low=0.1))  # no width that thin is allowed


def board(**stackup):
    b = Board(
        'z',
        outline=Outline(((0, 0), (10, 0), (10, 10), (0, 10))),
        stackup=Stackup(4, **stackup),
        fabrication=Fabrication(track_width=0.1, clearance=0.1),
    )
    n = {k: b.net(k) for k in ('S', 'DP', 'DM', 'GND')}
    b.plane(n['GND'], layer='In1.Cu')
    b.plane(n['GND'], layer='In2.Cu')
    return b, n


class Annotation(unittest.TestCase):
    def rows(self, b):
        return {r['id']: r for r in findings(b, None) if r['id'].startswith('impedance:')}

    def test_declared_width_against_the_target(self):
        b, n = board(**FOUR)
        b.route_net(n['S'], width_mm=0.37, layers=['F.Cu', 'B.Cu'])
        b.impedance(n['S'], ohms=50, tolerance_pct=10, reason='antenna feed')
        row = self.rows(b)['impedance:S']
        self.assertEqual(row['status'], 'pass')
        self.assertEqual([c['layer'] for c in row['evidence']['layers']], ['F.Cu', 'B.Cu'])
        self.assertEqual(b.intent['requirements'][-1]['check'], 'impedance')

    def test_a_miss_states_the_width_that_meets_it(self):
        b, n = board(**FOUR)
        b.route_net(n['S'], width_mm=0.15, layers=['F.Cu'])
        b.impedance(n['S'], ohms=50, tolerance_pct=5, reason='antenna feed')
        row = self.rows(b)['impedance:S']
        self.assertEqual(row['status'], 'fail')
        self.assertIn('would give the target', row['reason'])
        width = row['evidence']['layers'][0]['width_for_target_mm']
        self.assertAlmostEqual(width, 0.38, delta=0.03)

    def test_pair_uses_its_gap_and_says_when_nothing_fits(self):
        b, n = board(**FOUR)
        b.route_net(n['DP'], width_mm=0.33, layers=['F.Cu'])
        b.route_net(n['DM'], width_mm=0.33, layers=['F.Cu'])
        with self.assertRaises(DesignError):
            b.impedance((n['DP'], n['DM']), ohms=90, reason='usb')  # the pair is not declared yet
        b.diff_pair(n['DP'], n['DM'], gap_mm=0.15, max_skew_mm=1, max_uncoupled_mm=3, reason='usb')
        b.impedance((n['DP'], n['DM']), ohms=90, tolerance_pct=10, reason='usb')
        b.impedance((n['DP'], n['DM']), ohms=300, tolerance_pct=10, reason='impossible', id='too-high')
        rows = {r['id']: r for r in findings(b, None)}
        self.assertEqual(rows['impedance:DP/DM']['status'], 'pass')
        self.assertEqual(rows['impedance:DP/DM']['evidence']['layers'][0]['gap_mm'], 0.15)
        self.assertEqual(rows['too-high']['status'], 'fail')
        self.assertIn('no width from 0.1 mm at gap 0.15 mm', rows['too-high']['reason'])

    def test_without_permittivity_unverified(self):
        b, n = board(copper_oz=FOUR['copper_oz'], dielectric_mm=FOUR['dielectric_mm'])
        b.impedance(n['S'], ohms=50, reason='feed')
        row = self.rows(b)['impedance:S']
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('dielectric_er', row['reason'])
        self.assertIn('an example only', row['reason'])

    def test_rejects_bad_declarations(self):
        b, n = board(**FOUR)
        for kwargs in (dict(ohms=0), dict(ohms=50, tolerance_pct=0), dict(ohms=50, min_fraction=1.5)):
            with self.assertRaises(DesignError):
                b.impedance(n['S'], reason='x', **kwargs)


class SavedBoard(unittest.TestCase):
    """audit_impedances on canned tracks, as the KiCad worker hands them over."""

    def design(self, items, pairs=()):
        stack = stack_of(Stackup(4, **FOUR).to_dict())
        intent = dict(impedances=items, cross_section=stack, diff_pairs=list(pairs))
        return dict(intent_json=json.dumps(intent), layers=[dict(name=n) for n in stack['layers']])

    def item(self, nets, ohms):
        return dict(id='impedance:' + '/'.join(nets), nets=nets, ohms=ohms, tolerance_pct=10, min_fraction=0.9)

    def test_share_in_window_and_the_worst_place(self):
        tracks = {'S': [(0, 0, 20 * MM, 0, 370000, 0), (20 * MM, 0, 22 * MM, 0, 150000, 0)]}
        plane = lambda layer, x, y: (None, 1, True)
        row = audit_impedances(self.design([self.item(['S'], 50)]), tracks, plane)[0]
        self.assertEqual(row['status'], 'pass')
        self.assertAlmostEqual(row['in_window_fraction'], 20 / 22, delta=0.01)
        self.assertEqual(row['worst']['width_mm'], 0.15)
        self.assertEqual(row['worst']['layer'], 'F.Cu')
        self.assertIn('worst', row['impedance_said'])

    def test_no_plane_under_it_is_not_inside(self):
        tracks = {'S': [(0, 0, 20 * MM, 0, 370000, 0)]}
        gap = lambda layer, x, y: (None, None if x > 10 * MM else 1, True)
        row = audit_impedances(self.design([self.item(['S'], 50)]), tracks, gap)[0]
        self.assertNotEqual(row['status'], 'pass')
        self.assertAlmostEqual(row['in_window_fraction'], 0.5, delta=0.02)
        unfilled = audit_impedances(self.design([self.item(['S'], 50)]), tracks, lambda l, x, y: (None, 1, False))
        self.assertEqual(unfilled[0]['status'], 'unverified')

    def test_pair_coupled_and_apart(self):
        a = [(0, 0, 10 * MM, 0, 330000, 0)]
        b = [(0, 480000, 10 * MM, 480000, 330000, 0)]  # 0.15 mm edge gap
        pair = dict(a='DP', b='DM', gap_nm=150000)
        row = audit_impedances(self.design([self.item(['DP', 'DM'], 90)], [pair]), {'DP': a, 'DM': b},
                               lambda layer, x, y: (None, 1, True))[0]  # fmt: skip
        self.assertEqual(row['status'], 'pass')
        far = [(0, 3 * MM, 10 * MM, 3 * MM, 330000, 0)]
        row = audit_impedances(self.design([self.item(['DP', 'DM'], 90)], [pair]), {'DP': a, 'DM': far},
                               lambda layer, x, y: (None, 1, True))[0]  # fmt: skip
        self.assertEqual(row['status'], 'fail')  # apart: two single lines, 2 x 47 ohm


if __name__ == '__main__':
    unittest.main()
