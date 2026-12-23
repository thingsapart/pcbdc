# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.panel without KiCad: arrangement, what each board side faces, tab planning, mouse bites, copying items.

Boards are built in memory (outline and parts) instead of loaded from a routed seed."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import panel as P


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def board(name, outline, parts=(), prefix=''):
    b = P.PanelBoard(name, Path(name + '.kicad_pcb'), prefix)
    b.outline, b.parts = list(outline), list(parts)
    return b


def panel(*boards, fill=False, frame=None, tabs=P.Tabs()):
    p = P.Panel('test', Path('.'))
    p.boards, p.fill, p.frame, p.tabs = list(boards), fill, frame, tabs
    return p


class Sources(unittest.TestCase):
    def test_a_board_without_a_source_comes_from_the_project_table(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(P, 'load_board'):
            root = Path(tmp)
            (root / 'panels').mkdir()
            (root / 'panels/boards.json').write_text(
                json.dumps(dict(core=dict(board='core_v2', source='runs/r/x.kicad_pcb')))
            )
            b = P.Panel('test', root).board('core')
            self.assertEqual((b.name, b.source), ('core_v2', root / 'runs/r/x.kicad_pcb'))
            with self.assertRaisesRegex(ValueError, 'no source given'):
                P.Panel('test', root).board('mixer')


class Arrange(unittest.TestCase):
    def test_a_column_stacks_a_channel_apart_and_aligns(self):
        a, b = board('a', rect(10, 10, 60, 30)), board('b', rect(0, 0, 20, 10), prefix='B_')
        p = panel(a, b)
        p.column(a, b, align='right')
        self.assertEqual(b.box, (40.0, 32.0, 60.0, 42.0))

    def test_a_row_and_a_grid(self):
        a, b, c = (board(n, rect(0, 0, 10, 5), prefix=n) for n in 'abc')
        p = panel(a, b, c)
        p.row(a, b, c)
        self.assertEqual([x.box[0] for x in (a, b, c)], [0.0, 12.0, 24.0])
        p.grid(a, b, c, columns=2)
        self.assertEqual(c.box[:2], (0.0, 7.0))


class Sides(unittest.TestCase):
    def test_board_to_board_seams_are_listed_once(self):
        a, b = board('a', rect(0, 0, 50, 20)), board('b', rect(0, 22, 50, 42), prefix='B_')
        sides = P.free_sides(panel(a, b))
        self.assertEqual([(s['board'], s['facing']) for s in sides], [(0, 1)])

    def test_with_fill_the_space_beside_a_short_board_is_waste(self):
        a, b = board('a', rect(0, 0, 50, 20)), board('b', rect(0, 22, 20, 42), prefix='B_')
        facing = {(s['board'], s['facing']) for s in P.free_sides(panel(a, b, fill=True))}
        self.assertEqual(facing, {(0, 1), (0, 'waste'), (1, 'waste')})

    def test_a_frame_makes_every_outer_side_free(self):
        a = board('a', rect(0, 0, 50, 20))
        self.assertEqual(len(P.free_sides(panel(a, frame=P.Frame()))), 4)


class Tabs(unittest.TestCase):
    def test_near_both_ends_and_the_middle_of_a_long_side(self):
        a, b = board('a', rect(0, 0, 100, 20)), board('b', rect(0, 22, 100, 42), prefix='B_')
        tabs, sides = P.plan_tabs(panel(a, b))
        xs = sorted(t['centre'][0] for t in tabs)
        self.assertEqual((sides[0]['asked'], sides[0]['placed']), (3, 3))
        self.assertLess(xs[0], 10)
        self.assertAlmostEqual(xs[1], 50, delta=1)
        self.assertGreater(xs[2], 90)

    def test_a_part_near_the_edge_moves_the_tab(self):
        part = dict(ref='U1', placed=True, courtyard=(45, 17, 55, 19.6), pads=[])  # 0.4 mm from the edge at y 20
        a, b = board('a', rect(0, 0, 100, 20), [part]), board('b', rect(0, 22, 100, 42), prefix='B_')
        tabs, _ = P.plan_tabs(panel(a, b))
        for tab in tabs:  # no tab spans the part (plus the margin along the edge)
            lo, hi = tab['centre'][0] - tab['width'] / 2, tab['centre'][0] + tab['width'] / 2
            self.assertTrue(hi <= 44.75 + 1e-6 or lo >= 55.25 - 1e-6, (lo, hi))

    def test_a_part_fitted_by_hand_does_not(self):
        part = dict(ref='SW1', placed=False, courtyard=(45, 17, 55, 19.6), pads=[])
        a, b = board('a', rect(0, 0, 100, 20), [part]), board('b', rect(0, 22, 100, 42), prefix='B_')
        tabs, _ = P.plan_tabs(panel(a, b))
        self.assertAlmostEqual(sorted(t['centre'][0] for t in tabs)[1], 50, delta=1)

    def test_a_hand_fitted_part_over_the_edge_still_does(self):
        part = dict(ref='J1', placed=False, courtyard=(45, 17, 55, 21.5), pads=[])  # overhangs into the channel
        a, b = board('a', rect(0, 0, 100, 20), [part]), board('b', rect(0, 22, 100, 42), prefix='B_')
        tabs, _ = P.plan_tabs(panel(a, b))
        for tab in tabs:
            lo, hi = tab['centre'][0] - tab['width'] / 2, tab['centre'][0] + tab['width'] / 2
            self.assertTrue(hi <= 44.75 + 1e-6 or lo >= 55.25 - 1e-6, (lo, hi))

    def test_mouse_bites_stay_inside_the_tab_spread_at_jlc_spacing(self):
        bites = P.MouseBites()
        for width in (5.0, 3.5, 2.0):
            tab = dict(centre=(50.0, 20.0), d=(1.0, 0.0), n=(0.0, 1.0), width=width)
            holes = P.bite_holes(tab, 1.6, bites)
            xs = sorted({round(x, 4) for x, _ in holes})
            self.assertEqual(sorted({round(y, 3) for _, y in holes}), [20.35, 21.25])  # 0.05 from each edge
            self.assertGreaterEqual(min(xs) - 0.3, 50 - width / 2 + bites.side_margin - 1e-6)  # inside, with a margin
            self.assertLessEqual(max(xs) + 0.3, 50 + width / 2 - bites.side_margin + 1e-6)
            gaps = [b - a - 0.6 for a, b in zip(xs, xs[1:])]
            self.assertTrue(all(g >= bites.min_gap - 1e-6 for g in gaps), gaps)
        self.assertEqual(len(P.bite_holes(dict(tab, width=5.0), 1.6, bites)) // 2, 5)  # JLC: 5-8 per 5 mm tab

    def test_tabs_are_as_wide_as_fits(self):
        # the middle tab's share of the side (about x 34-66) is blocked but for a 3 mm gap at x 46.5-49.5
        parts = [
            dict(ref='U1', placed=True, courtyard=(30, 17, 46.5, 19.6), pads=[]),
            dict(ref='U2', placed=True, courtyard=(49.5, 17, 70, 19.6), pads=[]),
        ]
        a, b = board('a', rect(0, 0, 100, 20), parts), board('b', rect(0, 22, 100, 42), prefix='B_')
        tabs, sides = P.plan_tabs(panel(a, b))
        middle = sorted(tabs, key=lambda t: t['centre'][0])[1]
        self.assertAlmostEqual(middle['centre'][0], 48.0, delta=0.15)
        self.assertEqual(middle['width'], 2.5)  # 3 mm less the 0.25 mm margins
        self.assertEqual(sorted(sides[0]['widths']), [2.5, 5.0, 5.0])


class Support(unittest.TestCase):
    """support() on a hand-made worker answer: pieces 0 (board a), 1 (board b), 2 (a waste piece held by b only)."""

    def answer(self, panel_, tabs, pieces_of_ends):
        probes = [q for pair in pieces_of_ends for q in pair] + [0, 1]
        apart = [dict(area_mm2=1000.0, bbox=[0, 0, 100, 20]), dict(area_mm2=400.0, bbox=[0, 22, 20, 42]),
                 dict(area_mm2=50.0, bbox=[30, 22, 40, 30])]  # fmt: skip
        return P.support(panel_, tabs, dict(probes=probes, apart=apart))

    def tab(self, x, y=20.0, width=5.0):
        return dict(centre=(x, y), d=(1.0, 0.0), n=(0.0, 1.0), width=width)

    def test_a_board_on_one_tab_is_warned_and_the_tab_is_critical(self):
        a, b = board('a', rect(0, 0, 100, 20)), board('b', rect(0, 22, 20, 42), prefix='B_')
        s = self.answer(panel(a, b), [self.tab(10)], [(0, 1)])['boards']['b']
        self.assertEqual((s['tabs'], s['critical_tabs']), (1, 1))
        self.assertTrue(any('1 tab only' in w for w in s['warnings']))

    def test_tabs_on_one_side_of_a_long_board_are_a_lever(self):
        a, b = board('a', rect(0, 0, 100, 20)), board('b', rect(0, 22, 8, 82), prefix='B_')  # 60 mm out from 2 tabs
        tabs = [self.tab(2, width=2.0), self.tab(6, width=2.0)]
        s = self.answer(panel(a, b), tabs, [(0, 1), (0, 1)])['boards']['b']
        self.assertTrue(any('one side only' in w for w in s['warnings']), s)

    def test_a_waste_piece_held_by_one_board_holds_nothing(self):
        a, b = board('a', rect(0, 0, 100, 20)), board('b', rect(0, 22, 20, 42), prefix='B_')
        tabs = [self.tab(5), self.tab(15), self.tab(30, y=30.0), self.tab(35, y=30.0)]
        result = self.answer(panel(a, b), tabs, [(0, 1), (0, 1), (1, 2), (1, 2)])
        self.assertEqual(result['boards']['b']['tabs'], 2)  # the two to the idle waste piece do not count
        self.assertEqual([w['holds'] for w in result['waste']], [False])


class Turn(unittest.TestCase):
    def test_kicad_quarter_turns(self):
        self.assertEqual(P.turn((0.0, 1.0), 90), (1.0, 0.0))  # KiCad's sense: x' = x cos a + y sin a
        self.assertEqual(P.turn((0.0, 1.0), 270), (-1.0, 0.0))
        self.assertEqual(P.turn((2.0, 3.0), 180), (-2.0, -3.0))

    def test_a_turned_board_arranges_by_its_turned_box(self):
        a, b = board('a', rect(0, 0, 50, 10)), board('b', [P.turn(p, 90) for p in rect(0, 0, 10, 30)], prefix='B_')
        b.rotation = 90
        p = panel(a, b)
        p.column(a, b)
        self.assertEqual(b.box, (0.0, 12.0, 30.0, 22.0))


class Copy(unittest.TestCase):
    def test_items_move_and_take_the_prefix(self):
        b = board('b', rect(0, 0, 1, 1), prefix='E_')
        b.dx, b.dy = 10.0, -5.0
        fp = ('(footprint "R" (layer "F.Cu") (uuid "0f0f0f0f-0000-0000-0000-000000000000") (at 1 2 90) '
              '(property "Reference" "R1") (pad "1" smd rect (at 0.5 0) (net "GND")))')  # fmt: skip
        out = P.copy_item(fp, b)
        self.assertIn('(at 11.000000 -3.000000 90)', out)
        self.assertIn('(at 0.5 0)', out)  # pads stay relative to the footprint
        self.assertIn('"E_R1"', out)
        self.assertIn('(net "E_GND")', out)
        seg = P.copy_item('(segment (start 0 0) (end 1 0) (net "VCC"))', b)
        self.assertIn('(start 10.000000 -5.000000)', seg)

    def test_vcut_lines_run_across_the_panel(self):
        a, b = board('a', rect(0, 0, 50, 20)), board('b', rect(0, 20, 50, 40), prefix='B_')
        p = panel(a, b)
        p.separation = P.VCut()
        self.assertEqual(P.vcut_lines(p), [((0.0, 20.0), (50.0, 20.0))])


if __name__ == '__main__':
    unittest.main()
