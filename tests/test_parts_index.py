# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.jlc: index build from local sources, classes, price breaks, order quantities, queries."""

import csv
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pcbdc import jlc as P

CATALOGUE = [
    # lcsc, mfr, manufacturer, package, category, subcategory, library_type, preferred, stock, joints, price, attributes, attrition
    (
        25105,
        '0402WGF330JTCE',
        'UNI-ROYAL',
        '0402',
        'Resistors',
        'Chip Resistor - Surface Mount',
        'base',
        0,
        1000,
        2,
        '1-999:0.0012,1000-2999:0.0009,3000-:0.0008',
        '{"Resistance":"33Ω"}',
        '{"lossNumber":10,"leastPatchNumber":20,"minPurchaseNum":1}',
    ),
    (
        8523,
        'RB521S-30',
        'CJ',
        'SOD-523',
        'Diodes',
        'Schottky Diodes',
        'expand',
        0,
        5000,
        2,
        '1-499:0.0194,500-:0.0155',
        '{"Voltage - DC Reverse(Vr)":"30V"}',
        '{"lossNumber":8,"leastPatchNumber":20,"minPurchaseNum":1}',
    ),
    (
        7502714,
        'B5819WT',
        'HJC',
        'SOD-523',
        'Diodes',
        'Schottky Diodes',
        'expand',
        0,
        9000,
        2,
        '1-499:0.0159,500-:0.012',
        '{"Voltage - DC Reverse(Vr)":"40V"}',
        '{"lossNumber":6,"leastPatchNumber":20,"minPurchaseNum":1}',
    ),
    (1, 'GONE', 'X', 'SOD-523', 'Diodes', 'Schottky Diodes', 'expand', 0, 0, 2, '1-:1', '{}', '{}'),
]


class PartsIndexTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        full = self.dir / 'full.sqlite3'
        con = sqlite3.connect(full)
        con.execute(
            'CREATE TABLE jlc_components (lcsc INTEGER PRIMARY KEY, mfr, manufacturer, package, category, subcategory, '
            'library_type, preferred, stock, joints, price, attributes, attrition)'
        )
        con.executemany('INSERT INTO jlc_components VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', CATALOGUE)
        con.commit()
        con.close()
        econ = self.dir / 'economic-parts.csv'
        with econ.open('w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, ['code', 'library', 'deleted', 'firstSeen', 'lastSeen', 'pcbaMinQty'])
            w.writeheader()
            w.writerow(
                dict(
                    code='C7502714',
                    library='expand',
                    deleted='0',
                    firstSeen='2026-06-07 00:00:00',
                    lastSeen='2026-11-20 00:00:00',
                    pcbaMinQty='20',
                )
            )
        self.meta = P.build_index(full, econ, self.dir / 'parts.sqlite3')
        self.con = P.connect(self.dir / 'parts.sqlite3')

    def test_build_keeps_stocked_and_classifies(self):
        self.assertEqual(self.meta['parts'], 3)  # out-of-stock part dropped
        self.assertEqual(P.get(self.con, 'C25105')[0]['class'], 'Basic')
        self.assertEqual(P.get(self.con, 'C7502714')[0]['class'], 'Preferred')  # from the economic list
        self.assertEqual(P.get(self.con, 'RB521S-30')[0]['class'], 'Extended')
        self.assertEqual(P.get(self.con, 'C1'), [])

    def test_prices_and_order_quantity(self):
        r = P.get(self.con, 'C25105')[0]
        self.assertEqual(P.order_qty(r, 5), 20)  # minimum patch quantity
        self.assertEqual(P.order_qty(r, 2000), 2010)  # plus attrition
        self.assertAlmostEqual(P.unit_price(r['price'], 2010), 0.0009)
        self.assertEqual(P.prices(r['price'])[0], (1, 999, 0.0012))

    def test_search_economic_alternatives(self):
        r = P.get(self.con, 'C8523')[0]
        alts = P.search(
            self.con, ['p.sub=?', 'p.pkg=?', 'p.lcsc<>?'], [r['sub'], r['pkg'], r['lcsc']], 10, 'econ', 100, 5
        )
        self.assertEqual([P.code(x) for x in alts], ['C7502714'])
        self.assertEqual(json_attr(alts[0], 'Voltage - DC Reverse(Vr)'), '40V')

    def test_index_location(self):
        old = dict(os.environ)
        try:
            os.environ['PCBDC_JLC_INDEX'] = str(self.dir)
            self.assertEqual(P.index_path(), self.dir / 'parts.sqlite3')
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_board_classes_and_cost(self):
        project = self.dir / 'project'
        (project / 'designs').mkdir(parents=True)
        (project / 'pcbdc.toml').write_text('[project]\nname = "parts-test"\ndesigns = "designs"\n')
        (project / 'designs' / 'demo.py').write_text(DEMO_BOARD)
        old = dict(os.environ)
        try:
            os.environ['PCBDC_PROJECT'] = str(project)
            report = P.board_classes(self.con, ['demo'], alternatives=True)
            lines, unpriced = P.price_orders(self.con, ['A=demo*2'], 5)
        finally:
            os.environ.clear()
            os.environ.update(old)
        rows = {r['ref']: r for r in report['parts']}
        self.assertEqual(list(rows), ['R1', 'D1', 'D2', 'X1'])  # the hand-assembled connector is not listed
        self.assertEqual([rows[ref].get('library') for ref in rows], ['Basic', 'Extended', 'Preferred', None])
        self.assertEqual(rows['D1']['declared_mismatch'], 'Basic')
        self.assertEqual([x['lcsc'] for x in rows['D1']['economic_alternatives']], ['C7502714'])
        self.assertEqual(rows['X1']['status'], 'unresolved')
        summary = report['summary']
        self.assertEqual((summary['parts'], summary['unresolved'], summary['extended']), (4, 1, {'C8523': ['D1']}))
        self.assertEqual(summary['estimated_extended_fees_usd'], P.FEE)

        self.assertEqual(sorted((r['ref'], r['reason']) for r in unpriced), [
            ('J1', 'hand assembly / excluded'),
            ('X1', 'no LCSC code'),
        ])  # fmt: skip
        diode = next(r for r in lines if r['ref'] == 'D1')
        self.assertEqual((diode['placements'], diode['order_qty'], diode['fee']), (10, 20, P.FEE))
        self.assertAlmostEqual(diode['parts'], 20 * 0.0194)
        self.assertAlmostEqual(diode['joint'], 2 * 10 * P.JOINT_FEE)
        text = P.cost_report('Cost', 'terms', lines, unpriced, 5)
        self.assertIn('**Total $3.83** for 5 sets = **$0.77 per set**', text)
        self.assertIn('| power | 3.83 | 0.77 | 0.73 | 3.00 | 0.10 | 30 | 1 |', text)
        self.assertIn('| power/input | 3.42 | 0.68 | RB521S-30 (E) $3.42 |', text)
        self.assertIn('| demo | X1 | crystal | clock | no LCSC code |', text)


DEMO_BOARD = """
from types import SimpleNamespace as NS


def part(value, module, **procurement):
    return NS(value=value, module=module, footprint='F', population=None, exclude_from_bom=False,
              procurement=procurement)


def build():
    return NS(components={
        'R1': part('33R', 'power/filter', lcsc='C25105'),
        'D1': part('RB521S-30', 'power/input', mpn='RB521S-30', jlc_class='Basic'),
        'D2': part('B5819WT', 'power/filter', note='fit C7502714'),
        'X1': part('crystal', 'clock'),
        'J1': part('socket', 'power/input', kind='hand_assembly', lcsc='C25105'),
    })
"""


def json_attr(row, name):
    import json

    return json.loads(row['attributes'])[name]


if __name__ == '__main__':
    unittest.main()
