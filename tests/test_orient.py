# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.orient: reading a house footprint, aligning it to the board's pads, and the CPL pose that follows.

The decisive test is end to end: the board's pads placed at KiCad's pose and the house's pads placed at the pose
`pose` returns must be the same copper, for every rotation, offset and board angle."""

import json
import math
import tempfile
import unittest
from pathlib import Path

from pcbdc import orient
from pcbdc.orient import Pad, align, pose, turned

SOT23 = [Pad('1', -1.1, 0.95, 1.4, 0.6), Pad('2', -1.1, -0.95, 1.4, 0.6), Pad('3', 1.1, 0.0, 1.4, 0.6)]


def house_of(board, degrees, dx, dy):
    """The house drawing of a footprint: the board's pads turned back by `degrees` about a shifted origin."""
    return [turned(Pad(p.number, p.x - dx, p.y - dy, p.w, p.h), -degrees % 360) for p in board]


def world(pads, x, y, angle):
    a = math.radians(angle)
    return sorted(
        (p.number, round(x + p.x * math.cos(a) - p.y * math.sin(a), 6), round(y + p.x * math.sin(a) + p.y * math.cos(a), 6))
        for p in pads
    )  # fmt: skip


class Align(unittest.TestCase):
    def test_rotation_and_offset_are_found_and_the_placements_agree(self):
        for degrees in (0, 90, 180, 270):
            for dx, dy in ((0, 0), (0.4, -1.6)):
                house = house_of(SOT23, degrees, dx, dy)
                found = align(SOT23, house)
                self.assertEqual((found['status'], found['rotation_deg']), ('solved', degrees))
                record = dict(found, status='solved')
                for angle in (0, 90, 135, 270):
                    x, y, a = pose(record, 12.0, -7.0, angle, False)
                    self.assertEqual(world(SOT23, 12.0, -7.0, angle), world(house, x, y, a))

    def test_house_pads_a_little_further_out_still_agree(self):
        house = [Pad(p.number, p.x * 1.2, p.y, p.w, p.h) for p in house_of(SOT23, 180, 0, 0)]
        self.assertEqual(align(SOT23, house)['rotation_deg'], 180)

    def test_another_numbering_of_the_same_copper_is_unresolved(self):
        board = [Pad('1', -3, 1.85, 1, 1), Pad('1', 3, 1.85, 1, 1), Pad('2', -3, -1.85, 1, 1), Pad('2', 3, -1.85, 1, 1)]
        house = [Pad(str(i + 1), p.x, p.y, 1, 1) for i, p in enumerate(board)]
        found = align(board, house)
        self.assertEqual(found['status'], 'unresolved')
        self.assertIn('confirm by hand', found['reason'])

    def test_copper_that_does_not_fit_is_unresolved(self):
        house = [Pad('1', -1.1, 0.95, 1.4, 0.6), Pad('2', -1.1, -0.95, 1.4, 0.6), Pad('3', 1.1, 0.0, 1.4, 0.6),
                 Pad('4', 3.0, 3.0, 1.0, 1.0)]  # fmt: skip
        self.assertEqual(align(SOT23, house)['status'], 'unresolved')

    def test_symmetries_of_the_copper(self):
        chip = [Pad('1', -0.5, 0, 0.6, 0.6), Pad('2', 0.5, 0, 0.6, 0.6)]
        self.assertEqual(orient.symmetries(chip), [180])
        self.assertEqual(orient.symmetries(SOT23), [])


class HouseFootprint(unittest.TestCase):
    def test_easyeda_pads_are_read_about_the_origin_in_millimetres_y_up(self):
        record = dict(packageDetail=dict(title='SOT-23', dataStr=dict(
            head=dict(x='4000', y='3000'),
            shape=['PAD~RECT~4003.937~3003.74~3.937~2.5591~1~~1~0~pts~0~id~0~0~Y~0~0~0.4~4003.937,3003.74',
                   'TRACK~1~3~~4000 3000 4001 3001~id~0'])))  # fmt: skip
        title, pads = orient.house_pads(record)
        self.assertEqual(title, 'SOT-23')
        (pad,) = pads
        self.assertEqual(pad.number, '1')
        self.assertAlmostEqual(pad.x, 3.937 * 0.254)
        self.assertAlmostEqual(pad.y, -3.74 * 0.254)

    def test_the_cache_is_read_without_the_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'C1.json').write_text(json.dumps({}))
            self.assertIsNone(orient.fetch_house('C1', Path(tmp)))

    def test_saving_through_a_link_keeps_the_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared, link = Path(tmp) / 'shared.json', Path(tmp) / 'link.json'
            shared.write_text('{}')
            link.symlink_to('shared.json')
            orient.save(link, dict(records={}))
            self.assertTrue(link.is_symlink())
            self.assertEqual(json.loads(shared.read_text()), dict(records={}))


class Pose(unittest.TestCase):
    def test_undecided_records_and_turned_bottom_placements_give_none(self):
        self.assertIsNone(pose(None, 0, 0, 0, False))
        self.assertIsNone(pose(dict(status='unresolved', rotation_deg=0), 0, 0, 0, False))
        self.assertIsNone(pose(dict(status='solved', rotation_deg=90, offset_mm=[0, 0]), 0, 0, 0, True))
        self.assertEqual(pose(dict(status='solved', rotation_deg=180, offset_mm=[0, 0]), 1, 2, 30, True), (1, 2, 30))


if __name__ == '__main__':
    unittest.main()
