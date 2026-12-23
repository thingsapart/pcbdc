# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Part cards (Board.part_spec, pcbdc.specs): the declaration, the judgement of selected parts in a small parts index,
the receipt and its state, and the line `pcbdc check` prints."""

import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pcbdc import jlc, specs
from pcbdc.board import At, Board, DesignError, Outline, Pin, Stackup

ATTR = '{"lossNumber":5,"leastPatchNumber":20,"minPurchaseNum":1}'


def part(lcsc, mpn, package, subcategory, price, attributes, stock=5000):
    # lcsc, mfr, manufacturer, package, category, subcategory, library_type, preferred, stock, joints, price,
    # attributes, attrition
    return (lcsc, mpn, 'Maker', package, 'Category', subcategory, 'expand', 0, stock, 3, f'1-:{price}',
            json.dumps(attributes), ATTR)  # fmt: skip


CATALOGUE = [
    part(
        221841,
        'PCM12SMTR',
        'SMD',
        'Slide Switches',
        0.5,
        {'Circuit': 'SPDT', 'Voltage Rating': '6V', 'Current Rating': '300mA'},
    ),  # fmt: skip
    part(221842, 'SS-12D00', 'SMD', 'Slide Switches', 0.1, {'Circuit': 'SPDT', 'Voltage Rating': '12V'}),
    part(221843, 'SS-12D01', 'SMD', 'Slide Switches', 0.12, {'Circuit': 'SPDT', 'Current Rating': '500mA'}),
    part(999001, 'PCM12-MARKER', 'SMD', 'Wire Markers', 3.9, {'Color': 'white'}),  # sold beside the switch
    part(23186, '0603WAF5101T5E', '0603', 'Chip Resistor - Surface Mount', 0.001, {'Resistance': '5.1kΩ'}),
    part(23187, 'GOLD-5K1', '0603', 'Chip Resistor - Surface Mount', 0.2, {'Resistance': '5.1kΩ'}),
    part(23188, 'R-A', '0603', 'Chip Resistor - Surface Mount', 0.001, {'Resistance': '1kΩ'}),
    part(23189, 'R-B', '0603', 'Chip Resistor - Surface Mount', 0.002, {'Resistance': '2kΩ'}),
    part(23190, 'R-C', '0603', 'Chip Resistor - Surface Mount', 0.001, {'Resistance': '5.1kΩ'}),
    part(23191, 'R-D', '0603', 'Chip Resistor - Surface Mount', 0.002, {'Resistance': '5.1kΩ'}),
    part(23192, 'TIN-5K1', '0603', 'Chip Resistor - Surface Mount', 0.01, {'Resistance': '5.1kΩ'}),
    part(23193, 'GOLD-1K', '0603', 'Chip Resistor - Surface Mount', 0.5, {'Resistance': '1kΩ'}),
]


def index(directory):
    full = directory / 'full.sqlite3'
    con = sqlite3.connect(full)
    con.execute('CREATE TABLE jlc_components (lcsc INTEGER PRIMARY KEY, mfr, manufacturer, package, category, '
                'subcategory, library_type, preferred, stock, joints, price, attributes, attrition)')  # fmt: skip
    con.executemany('INSERT INTO jlc_components VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', CATALOGUE)
    con.commit()
    con.close()
    econ = directory / 'economic-parts.csv'
    with econ.open('w', newline='', encoding='utf-8') as f:
        csv.DictWriter(f, ['code', 'library', 'deleted', 'firstSeen', 'lastSeen', 'pcbaMinQty']).writeheader()
    jlc.build_index(full, econ, directory / 'parts.sqlite3')
    return jlc.connect(directory / 'parts.sqlite3')


def board(sw='C221841', r='C23186'):
    b = Board('cards', outline=Outline(((0, 0), (20, 0), (20, 10), (0, 10))), stackup=Stackup(2), root='.')
    n = {name: b.net(name) for name in ('A', 'B', 'C')}
    three = {k: Pin(k) for k in '123'}
    two = {k: Pin(k) for k in '12'}
    b.part('SW1', 'PCM12', 'X:SW', three, At(0, 0), 'x').pins(**{'1': n['A'], '2': n['B'], '3': None})
    b.part('R1', '5.1k', 'X:R', two, At(5, 0), 'x').pins(**{'1': n['B'], '2': n['C']})
    b.part('R2', '5.1k', 'X:R', two, At(9, 0), 'x').pins(**{'1': n['B'], '2': n['C']})
    b.sourcing('SW1', manufacturer='C&K', mpn='PCM12SMTR')
    b.supplier('SW1', lcsc=sw, jlc_class='Extended')
    for ref in ('R1', 'R2'):
        b.sourcing(ref, manufacturer='UNI', mpn='0603WAF5101T5E')
        b.supplier(ref, lcsc=r, jlc_class='Basic')
    b.part_spec('SW1', 'circuit~SPDT', 'v>=6V', 'i>=50mA', function='slide-switch', reason='budget 2.3')
    b.part_spec(('R1', 'R2'), 'r=5.1k', function='resistor', package='0603', reason='CC Rd, Type-C')
    return b


class Declaration(unittest.TestCase):
    def test_cards_are_recorded(self):
        cards = board().intent['part_specs']
        self.assertEqual(cards[0], dict(refs=['SW1'], conditions=['circuit~SPDT', 'v>=6V', 'i>=50mA'],
                                        reason='budget 2.3', function='slide-switch'))  # fmt: skip
        self.assertEqual(cards[1]['refs'], ['R1', 'R2'])

    def test_rejects_cards_that_say_nothing_checkable(self):
        b = board()
        for args, kwargs in (
            (('NOPE',), dict(function='resistor', reason='t')),
            (('R1',), dict(reason='t')),  # no kind
            (('R1', 'bad'), dict(function='resistor', reason='t')),
            (('R1',), dict(function='resistor', reason='')),
            (('R1', 'r=1k'), dict(function='resistor', reason='t')),  # R1 has its card already
        ):
            with self.subTest(args), self.assertRaises(DesignError):
                b.part_spec(*args, **kwargs)


class Judgement(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.con = index(self.dir)

    def rows(self, b, selections=None):
        return {r['ref']: r for r in specs.verify(b, 'cards', selections, self.con)['rows']}

    def test_the_right_parts_pass(self):
        rows = self.rows(board())
        self.assertEqual({ref: r['status'] for ref, r in rows.items()}, dict(SW1='pass', R1='pass', R2='pass'))
        self.assertEqual((rows['SW1']['lcsc'], rows['SW1']['source']), ('C221841', 'source'))

    def test_a_part_of_another_kind_fails_whatever_its_name(self):
        row = self.rows(board(sw='C999001'))['SW1']
        self.assertEqual(row['status'], 'fail')
        kind = row['lines'][0]
        self.assertEqual((kind['what'], kind['status']), ('function slide-switch', 'fail'))
        self.assertIn("'Wire Markers', not a slide-switch", kind['said'])
        self.assertIsNone(row['price'])  # alone in its subcategory: the price says nothing, the kind does

    def test_a_missing_rating_is_unverified_and_a_low_one_fails(self):
        row = self.rows(board(sw='C221842'))['SW1']  # 12 V but no current rating in the record
        self.assertEqual(row['status'], 'unverified')
        line = next(x for x in row['lines'] if x['what'] == 'i>=50mA')
        self.assertIn('read it in the datasheet', line['said'])
        b = board()
        b.intent['part_specs'][0]['conditions'] = ['v>=24V']
        self.assertEqual(self.rows(b)['SW1']['status'], 'fail')

    def test_price_note(self):
        self.assertIsNone(self.rows(board())['R1']['price'])
        # $0.20 against the 5.1k 0603 resistors that meet the card ($0.001-0.002): 3x and over $0.05 more
        note = self.rows(board(r='C23187'))['R1']['price']
        self.assertIn('that meet the same card', note['said'])
        self.assertEqual(note['peers'][:3], ['C23186', 'C23190', 'C23191'])
        self.assertIsNone(self.rows(board(r='C23192'))['R1']['price'])  # 10x, but a cent: no finding
        # SW1 at $0.50 has no peer: the cheaper switches lack a rating the card relies on, so nothing compares
        self.assertIsNone(self.rows(board())['SW1']['price'])

    def test_selection_database_wins_over_the_source(self):
        selections = dict(schema_version=2, parts={'p1': dict(lcsc='C999001')},
                          assignments={'cards': {'SW1': dict(part='p1', board='cards')}})  # fmt: skip
        row = self.rows(board(), selections)['SW1']
        self.assertEqual((row['lcsc'], row['source'], row['status']), ('C999001', 'selections', 'fail'))

    def test_a_part_not_in_the_index_is_unverified(self):
        row = self.rows(board(sw='C1'))['SW1']
        self.assertEqual((row['status'], row['lines'][0]['said']), ('unverified', 'not in the parts index'))


class Receipt(unittest.TestCase):
    def test_state_follows_the_cards_and_parts(self):
        root = Path(tempfile.mkdtemp())
        con = index(root)
        b = board()
        self.assertEqual(specs.receipt_state(b, 'cards', None, root)['state'], 'missing')
        path = specs.receipt_path(root, 'cards')
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(specs.verify(b, 'cards', None, con)))
        state = specs.receipt_state(b, 'cards', None, root)
        self.assertEqual(state['state'], 'pass')
        self.assertEqual(specs.receipt_line(state), 'part cards: 3 pass, 0 fail, 0 unverified')
        self.assertEqual(specs.receipt_state(board(sw='C999001'), 'cards', None, root)['state'], 'stale')
        changed = board()
        changed.intent['part_specs'][1]['conditions'] = ['r=1k']
        self.assertEqual(specs.receipt_state(changed, 'cards', None, root)['state'], 'stale')
        self.assertIn('run pcbdc parts verify', specs.receipt_line(dict(state='stale', rows=[])))
        plain = Board('plain', layers=2)
        self.assertEqual(specs.receipt_state(plain, 'plain', None, root)['state'], 'none')


class Check(unittest.TestCase):
    """`pcbdc check` reads the receipt: missing is said and passes, a current failing card fails the board."""

    def test_check_reads_the_receipt(self):
        import io
        import os
        from contextlib import redirect_stdout

        from pcbdc import cli

        root = Path(tempfile.mkdtemp())
        (root / 'boards').mkdir()
        (root / 'pcbdc.toml').write_text('[project]\nname = "cards"\nboards = "boards"\n')
        (root / 'boards' / 'cards.py').write_text(
            'import sys\nsys.path.insert(0, %r)\nfrom tests.test_part_specs import board\n\n\n'
            'def build():\n    return board(sw="C999001")\n' % str(Path(__file__).resolve().parents[1])
        )
        saved = dict(os.environ)
        os.environ['PCBDC_PROJECT'] = str(root)
        try:

            def run():
                out = io.StringIO()
                with redirect_stdout(out):
                    status = cli.main(['check', 'cards'])
                return status, out.getvalue()

            status, text = run()
            self.assertEqual(status, 0, text)
            self.assertIn('part cards missing: run pcbdc parts verify', text)
            path = specs.receipt_path(root, 'cards')
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(specs.verify(board(sw='C999001'), 'cards', None, index(root))))
            status, text = run()
            self.assertEqual(status, 1, text)
            self.assertIn("fail part-card:SW1 C999001: function slide-switch: subcategory 'Wire Markers'", text)
            self.assertIn('failed, a part card fails', text)
        finally:
            os.environ.clear()
            os.environ.update(saved)


if __name__ == '__main__':
    unittest.main()
