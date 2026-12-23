# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""route_quality (audits.py Part 5), its soft rows (check.quality_rows), the board-text reader, the seed order
and the pad shapes of views, on plain data: no KiCad, no engine."""

import json
import unittest

from pcbdc.audits import audit_power_widths, light_track, read_board_text, route_quality, segment_length
from pcbdc.check import quality_rows
from pcbdc.diagnose import quality_facts, seed_order

MM = 1_000_000
DESIGN = dict(nets=[dict(name='P', width_nm=400_000, preferred_width_nm=1_000_000), dict(name='S', width_nm=200_000)])


def pad(component, net, x, y, w=1.0, h=1.0):
    return dict(component=component, net=net, x=x * MM, y=y * MM, w=w * MM, h=h * MM)


def seg(x1, y1, x2, y2, width=1.0, layer=0):
    return (round(x1 * MM), round(y1 * MM), round(x2 * MM), round(y2 * MM), round(width * MM), layer)


def measure(tracks, pads, vias=None):
    return route_quality(DESIGN, {'P': tracks}, pads, vias)


class RouteQualityTest(unittest.TestCase):
    def test_straight_net(self):
        q = measure([seg(0, 0, 10, 0)], [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)])
        n = q['nets']['P']
        self.assertEqual(list(q['nets']), ['P'])  # S has no preferred width above its minimum
        self.assertEqual((n['length_mm'], n['reference_mm'], n['detour'], n['wide_share']), (10, 10, 1.0, 1.0))
        self.assertEqual((n['width_steps'], n['short_pieces'], n['between_pads'], n['narrow_far_mm']), (0, 0, 0, 0))
        self.assertEqual(q['score'], 0)

    def test_detour_is_priced_in_wasted_millimetres(self):
        q = measure([seg(0, 0, 0, 5), seg(0, 5, 10, 5), seg(10, 5, 10, 0)], [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)])
        n = q['nets']['P']
        self.assertEqual((n['length_mm'], n['detour']), (20, 2.0))
        self.assertEqual(q['score'], 10)  # 10 mm over the spanning tree; the corners join tracks of one width
        self.assertEqual(q['worst'], 'P')

    def test_neck_in_the_open_only_counts_away_from_pads(self):
        near = measure([seg(0, 0, 1, 0, 0.4), seg(1, 0, 10, 0)], [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)])
        self.assertEqual((near['nets']['P']['narrow_far_mm'], near['nets']['P']['width_steps']), (0, 1))
        pads = [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)]
        far = measure([seg(0, 0, 4, 0), seg(4, 0, 6, 0, 0.4), seg(6, 0, 10, 0)], pads)
        self.assertAlmostEqual(far['nets']['P']['narrow_far_mm'], 2.0, places=3)  # 3.5 mm from either pad edge
        edge = measure([seg(0, 0, 1.5, 0), seg(1.5, 0, 3.5, 0, 0.4), seg(3.5, 0, 10, 0)], pads)
        # the pad edge is at 0.5 mm, so 1.5 mm from it is x = 2.0: of the piece 1.5..3.5 only 2.0..3.5 is far
        self.assertAlmostEqual(edge['nets']['P']['narrow_far_mm'], 1.5, places=1)
        self.assertEqual(edge['nets']['P']['width_steps'], 2)

    def test_track_between_two_pads_of_another_part(self):
        pads = [pad('A', 'P', -5, 0), pad('B', 'P', 5, 0), pad('R', 'X', 0, -0.8), pad('R', 'Y', 0, 0.8)]
        q = measure([seg(-5, 0, 5, 0)], pads)
        self.assertEqual(q['nets']['P']['between_pads'], 1)
        beside = measure([seg(-5, 0, 5, 0)], pads[:2] + [pad('R', 'X', 0, -2.8), pad('R', 'Y', 0, -1.2)])
        self.assertEqual(beside['nets']['P']['between_pads'], 0)
        same_net = measure([seg(-5, 0, 5, 0)], pads[:2] + [pad('R', 'P', 0, -0.8), pad('R', 'Y', 0, 0.8)])
        self.assertEqual(same_net['nets']['P']['between_pads'], 0)  # a pad of the net itself is not an obstacle
        far_apart = measure([seg(-5, 0, 5, 0)], pads[:2] + [pad('R', 'X', 0, -4), pad('R', 'Y', 0, 4)])
        self.assertEqual(far_apart['nets']['P']['between_pads'], 0)  # the track crosses the part, not its pads

    def test_pieces_that_touch_are_one_passage(self):
        pads = [pad('A', 'P', -5, 0), pad('B', 'P', 5, 0), pad('R', 'X', 0, -0.8), pad('R', 'Y', 0, 0.8)]
        q = measure([seg(-5, 0, -0.1, 0), seg(-0.1, 0, 0.5, 0), seg(0.5, 0, 5, 0)], pads)
        self.assertEqual(q['nets']['P']['between_pads'], 1)

    def test_width_steps_and_short_pieces(self):
        pieces = [seg(0, 0, 3, 0, 1.0), seg(3, 0, 3.2, 0, 0.55), seg(3.2, 0, 3.4, 0, 0.7), seg(3.4, 0, 10, 0, 1.0)]
        q = measure(pieces, [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)], {'P': [(1 * MM, 0), (2 * MM, 0)]})
        n = q['nets']['P']
        self.assertEqual((n['width_steps'], n['short_pieces'], n['vias'], n['min_width_mm']), (3, 2, 2, 0.55))
        self.assertAlmostEqual(n['wide_share'], 9.6 / 10, places=3)

    def test_score_orders_good_before_bad(self):
        pads = [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)]
        good = measure([seg(0, 0, 10, 0)], pads)
        bad = measure([seg(0, 0, 0, 6), seg(0, 6, 10, 6, 0.4), seg(10, 6, 10, 0)], pads)
        self.assertLess(good['score'], bad['score'])
        seeds = [dict(seed=7, opens=0, hard_rows=[], quality=quality_facts(bad)),
                 dict(seed=9, opens=0, hard_rows=[], quality=quality_facts(good)),
                 dict(seed=10, opens=1, hard_rows=[], quality=quality_facts(good)),
                 dict(seed=11, opens=0, hard_rows=[dict(id='x')], quality=quality_facts(good))]  # fmt: skip
        self.assertEqual([s['seed'] for s in sorted(seeds, key=seed_order)], [9, 7, 11, 10])

    def test_a_signal_that_loops_round_the_board_costs_score(self):
        pads = [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0), pad('C', 'S', 0, 3), pad('D', 'S', 4, 3)]
        rail = [seg(0, 0, 10, 0)]
        loop = [seg(0, 3, 0, 9, 0.2), seg(0, 9, 4, 9, 0.2), seg(4, 9, 4, 3, 0.2)]
        short = route_quality(DESIGN, {'P': rail, 'S': [seg(0, 3, 4, 3, 0.2)]}, pads)
        self.assertEqual((short['score'], short['signal_excess_mm']), (0, 0))
        q = route_quality(DESIGN, {'P': rail, 'S': loop}, pads)
        self.assertEqual(
            (q['signals']['S']['detour'], q['signal_excess_mm'], q['score']), (4.0, 10, 10)
        )  # 16 - 1.5 x 4
        self.assertEqual((q['worst'], q['worst_signal']), ('P', 'S'))
        rows = {r['id']: r for r in quality_rows(q)}
        self.assertEqual((rows['detour:signals']['status'], rows['detour:signals']['cls']), ('fail', 'soft'))
        self.assertIn('S 16.0 mm (4.0x)', rows['detour:signals']['reason'])
        plane = route_quality(dict(DESIGN, planes=[dict(net=1)]), {'P': rail, 'S': loop}, pads)
        self.assertEqual(plane['signals'], {})  # a plane carries it: its taps say nothing about a detour

    def test_soft_rows(self):
        pads = [pad('A', 'P', 0, 0), pad('B', 'P', 10, 0)]
        ok = {r['id']: r for r in quality_rows(measure([seg(0, 0, 10, 0)], pads))}
        self.assertEqual({k: r['status'] for k, r in ok.items()}, {'detour:P': 'pass', 'necks:P': 'pass'})
        bad = {
            r['id']: r for r in quality_rows(measure([seg(0, 0, 0, 6), seg(0, 6, 10, 6, 0.4), seg(10, 6, 10, 0)], pads))
        }
        self.assertEqual({k: r['status'] for k, r in bad.items()}, {'detour:P': 'fail', 'necks:P': 'fail'})
        self.assertTrue(all(r['cls'] == 'soft' for r in bad.values()))
        self.assertIn('detour 2.2', bad['detour:P']['reason'])
        self.assertEqual(quality_rows({'error': 'boom'})[0]['status'], 'unverified')
        self.assertEqual(quality_rows(None), [])


LIGHT = {('R', '1')}


def pin(component, number, x, y):
    return dict(pad(component, 'P', x, y), number=number)


class LightTrackTest(unittest.TestCase):
    """light_track: only copper that serves nothing but light pads is spared."""

    pads = [pin('J', '1', 0, 0), pin('U', '1', 10, 0), pin('R', '1', 5, 5)]

    def spared(self, tracks, pads=None, vias=()):
        counted, light = light_track(tracks, pads or self.pads, vias, LIGHT)
        self.assertAlmostEqual(sum(map(segment_length, counted + light)), sum(map(segment_length, tracks)), delta=10)
        return round(sum(map(segment_length, light)) / MM, 2)

    def test_a_branch_is_spared_up_to_its_junction(self):
        self.assertEqual(self.spared([seg(0, 0, 10, 0), seg(5, 0, 5, 5, 0.4)]), 5)
        # ends inside the trunk's width, beside its centre line
        self.assertEqual(self.spared([seg(0, 0, 10, 0), seg(5, 0.3, 5, 5, 0.4)]), 4.7)

    def test_a_narrow_trunk_is_never_spared(self):
        self.assertEqual(self.spared([seg(0, 0, 10, 0, 0.4)]), 0)
        through = [seg(0, 0, 5, 5, 0.4), seg(5, 5, 10, 0, 0.4)]  # the only way to U runs through the light pad
        self.assertEqual(self.spared(through), 0)

    def test_what_is_not_clearly_light_counts(self):
        self.assertEqual(self.spared([seg(0, 0, 10, 0), seg(3, 0, 3, 4, 0.4)]), 0)  # a dangling stub
        loop = [
            seg(0, 0, 10, 0),
            seg(4, 0, 4, 5, 0.4),
            seg(4, 5, 5, 5, 0.4),
            seg(5, 5, 6, 5, 0.4),
            seg(6, 5, 6, 0, 0.4),
        ]
        self.assertEqual(self.spared(loop), 0)
        # from the light pad on to a via without track on another layer: the net goes on in a plane
        plane = [seg(0, 0, 10, 0), seg(5, 0, 5, 5, 0.4), seg(5, 5, 8, 5, 0.4)]
        self.assertEqual(self.spared(plane, vias=[(8 * MM, 5 * MM)]), 0)

    def test_a_branch_through_a_via_with_track_on_both_layers(self):
        tracks = [seg(0, 0, 10, 0), seg(5, 0, 5, 2, 0.4), seg(5, 2, 5, 5, 0.4, layer=1)]
        self.assertEqual(self.spared(tracks, vias=[(5 * MM, 2 * MM)]), 5)

    def test_the_width_audit_leaves_narrow_light_track_out_and_says_so(self):
        design = dict(
            nets=[dict(name='P', width_nm=400_000, preferred_width_nm=1_000_000)],
            components=[dict(reference=r) for r in ('J', 'U', 'R')],
            pads=[dict(component=i, net=0, number='1') for i in range(3)],
            intent_json=json.dumps(dict(power_widths=[dict(id='width:P', net='P', min_fraction=0.9)],
                                        circuit_devices=dict(R=dict(kind='resistor')))),
        )  # fmt: skip
        tracks = {'P': [seg(0, 0, 10, 0), seg(5, 0, 5, 5, 0.4)]}
        self.assertEqual(audit_power_widths(design, tracks)[0]['status'], 'fail')  # without the pads all track counts
        row = audit_power_widths(design, tracks, None, self.pads, {})[0]
        self.assertEqual((row['status'], row['fraction'], row['light_pads']), ('pass', 1.0, ['R.1']))
        self.assertAlmostEqual(row['light_nm'], 5 * MM)
        wide = {'P': [seg(0, 0, 10, 0), seg(5, 0, 5, 5)]}
        self.assertNotIn('light_nm', audit_power_widths(design, wide, None, self.pads, {})[0])  # laid wide: counted
        neck = {'P': [seg(0, 0, 4, 0), seg(4, 0, 10, 0, 0.4), seg(5, 0, 5, 5, 0.4)]}
        self.assertEqual(audit_power_widths(design, neck, None, self.pads, {})[0]['status'], 'fail')  # a real neck


BOARD = """(kicad_pcb (version 20260206)
  (footprint "X" (layer "F.Cu") (at 10 10 90)
    (property "Reference" "R1")
    (pad "1" smd roundrect (at -1 0 90) (size 0.8 1.6) (layers "F.Cu") (net "P"))
    (pad "2" smd roundrect (at 1 0 90) (size 0.8 1.6) (layers "F.Cu") (net "Q"))
    (pad "" np_thru_hole circle (at 0 2 90) (size 1 1) (layers "*.Cu")))
  (segment (start 9 10) (end 9 5) (width 0.4) (layer "F.Cu") (net "P"))
  (via (at 9 5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "P")))"""


class BoardTextTest(unittest.TestCase):
    def test_pads_follow_the_footprint_rotation(self):
        found = read_board_text(BOARD)
        by_number = {p['number']: p for p in found['pads']}
        # rotated 90 degrees counter-clockwise on a y-down page: local (-1, 0) goes to (0, +1)
        self.assertEqual((by_number['1']['x'], by_number['1']['y']), (10 * MM, 11 * MM))
        self.assertEqual((by_number['2']['x'], by_number['2']['y']), (10 * MM, 9 * MM))
        self.assertEqual((by_number['1']['w'], by_number['1']['h']), (1.6 * MM, 0.8 * MM))  # the pad angle is absolute
        self.assertFalse(by_number['']['copper'])
        self.assertEqual(found['tracks'], {'P': [(9 * MM, 10 * MM, 9 * MM, 5 * MM, 400_000, 0)]})
        self.assertEqual(found['vias'], {'P': [(9 * MM, 5 * MM)]})


class PadShapeTest(unittest.TestCase):
    def test_outlines_and_orientation(self):
        from pcbdc.views import _pad_outline, _pad_point

        xs = [x for x, _ in _pad_outline('Rect', (2 * MM, 1 * MM), 0, (0, 0))]
        self.assertEqual((min(xs), max(xs)), (-MM, MM))
        stadium = _pad_outline('Oval', (4 * MM, 2 * MM), 0, (0, 0))
        self.assertAlmostEqual(max(x for x, _ in stadium), 2 * MM)
        self.assertAlmostEqual(max(y for _, y in stadium), MM)
        rounded = _pad_outline('RoundRect', (2 * MM, 2 * MM), 0.25, (0, 0))
        self.assertAlmostEqual(max(x for x, _ in rounded), MM)
        pose = dict(x=0, y=0, angle_udeg=90_000_000, bottom=False)
        x, y = _pad_point(pose, dict(), dict(x=5, y=5), MM, 0, 0)  # counter-clockwise on a y-down page: +x goes to -y
        self.assertEqual((round(x - 5), round(y - 5)), (0, -MM))
        bottom = dict(pose, angle_udeg=0, bottom=True)
        self.assertEqual(_pad_point(bottom, dict(), dict(x=0, y=0), 0, MM, 0), (0, -MM))  # mirrored in y


if __name__ == '__main__':
    unittest.main()
