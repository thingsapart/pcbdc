# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.easyeda: conversion of a synthetic EasyEDA record (no network), notices and files written."""

import json
import tempfile
import unittest
from pathlib import Path

from pcbdc import compiler, easyeda, orient

LICENCE = 'Must prominently declare the source as JLCEDA/EasyEDA Official Library.'
SHAPES = [
    # SMD rectangle, 2 x 1 mm, pad 1 at (-1, 0) mm from the origin (4000, 3000)
    'PAD~RECT~3996.063~3000~7.874~3.937~1~~1~0~3992.126 2998.0315 4000 2998.0315 4000 3001.9685 3992.126 3001.9685~0~g1~0~~Y~0',
    # the same pad turned a quarter (EasyEDA width and height before rotation; corners after)
    'PAD~RECT~4003.937~3000~7.874~3.937~1~~2~0~4001.9685 2996.063 4005.9055 2996.063 4005.9055 3003.937 4001.9685 3003.937~90~g2~0~~Y~0',
    # a rectangle drawn as a polygon with doubled corners
    'PAD~POLYGON~4000~3010~3.937~3.937~1~~3~0~3998.0315 3008.0315 4001.9685 3008.0315 4001.9685 3008.0315 4001.9685 3011.9685 '
    '3998.0315 3011.9685~0~g3~0~~Y~0',
    # plated slot: oval 1.2 x 2 mm pad, hole 0.6 mm wide and 1 mm long
    'PAD~OVAL~4020~3000~4.724~7.874~11~~4~1.1811~~0~g4~3.937~~Y~0',
    'HOLE~4030~3000~1.9685~g5~0',
    'TRACK~0.5906~3~~3990 2990 4010 2990 4010 2992~g6~0',
    'CIRCLE~3990~2995~0.5~0.4~3~g7~0',
    'ARC~0.4~3~~M 3990 3020 A 5 5 0 0 1 4000 3020~~g8~0',
    'SOLIDREGION~99~~M 3988 2988 L 4012 2988 L 4012 3013 L 3988 3013 Z ~solid~g9~~~~0',
    'SOLIDREGION~1~~M 3998 3015 L 4002 3015 L 4002 3017 L 3998 3017 Z ~solid~g10~~~~0',
    'SVGNODE~{}',
]
RECORD = dict(
    title='PART-1',
    updated_at='2026-12-01',
    packageDetail=dict(
        title='TEST-PKG',
        dataStr=dict(head=dict(x=4000, y=3000, c_para=dict(license=LICENCE)), shape=SHAPES),
    ),
)


def pads(text):
    tree = compiler.parse(text)
    return {p[1]: p for p in tree if isinstance(p, list) and p and p[0] == 'pad'}


def child(item, name):
    return next(v for v in item if isinstance(v, list) and v and v[0] == name)


class EasyEdaTest(unittest.TestCase):
    def test_conversion(self):
        text, notes = easyeda.convert(RECORD, 'TEST-PKG_C1', 'C1')
        p = pads(text)
        self.assertEqual(child(p['1'], 'at')[1:3], ['-1', '0'])
        self.assertEqual(child(p['1'], 'size')[1:], ['2', '1'])
        self.assertEqual(child(p['2'], 'size')[1:], ['1', '2'])  # the corners decide: turned, no angle left
        self.assertEqual(len(child(p['2'], 'at')), 3)
        self.assertEqual(p['3'][3], 'rect')  # polygon with doubled corners is a rectangle
        self.assertEqual(p['4'][2:4], ['thru_hole', 'oval'])
        self.assertEqual(child(p['4'], 'drill')[1:], ['oval', '0.6', '1'])  # slot along the long side
        self.assertEqual(p[''][2], 'np_thru_hole')
        self.assertIn('(attr through_hole)', text)
        self.assertIn('fp_arc', text)
        self.assertIn('"F.CrtYd"', text)
        self.assertIn(LICENCE, text)  # the record's notice travels with the footprint
        self.assertIn('Source: JLCEDA/EasyEDA Official Library', text)
        self.assertTrue(any('top copper' in n for n in notes))
        # The pad centres agree with the house reading of the same record (orient: y up).
        house = {h.number: h for h in orient.house_pads(RECORD)[1]}
        for number in ('1', '2', '4'):
            x, y = map(float, child(p[number], 'at')[1:3])
            self.assertAlmostEqual(x, house[number].x, places=3)
            self.assertAlmostEqual(-y, house[number].y, places=3)

    def test_import_writes_notices(self):
        folder = Path(tempfile.mkdtemp()) / easyeda.LIBRARY
        path, _notes = easyeda.import_footprint('C1', folder, record=RECORD)
        self.assertEqual(path.name, 'TEST-PKG_C1.kicad_mod')
        source = json.loads((folder / 'TEST-PKG_C1.source.json').read_text())
        self.assertEqual(source['licence'], LICENCE)
        self.assertEqual(source['footprint'], 'EasyEDA_personal:TEST-PKG_C1')
        self.assertIn('personal use only', (folder / 'README.md').read_text())
        with self.assertRaises(ValueError):
            easyeda.import_footprint('C2', folder, record={})


if __name__ == '__main__':
    unittest.main()
