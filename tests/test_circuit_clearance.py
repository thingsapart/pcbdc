# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Height against clearance regions (pcbdc/circuit/clearance.py; docs/circuit/internals.md 8) on the clearance
fixture."""

import json
import os
import tempfile
import unittest
from functools import reduce
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import DesignError
from pcbdc.circuit import ic, port, report
from pcbdc.circuit.clearance import move, package, to_side
from pcbdc.circuit.contracts import BASELINE
from pcbdc.circuit.testing import _mutation, flips, model, refit, remove, strip_evidence
from pcbdc.compiler import compile_design
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_clearance_fixture')
build = FIXTURE.build
STRIP, CELL = 'circuit:height:display-strip', 'circuit:height:cell'


def rows(*mutations, **build_args):
    board = build(**build_args)
    netlist = reduce(lambda changed, mutation: mutation(changed), mutations, board.circuit.netlist())
    return {row['id']: row for row in circuit.evaluate(netlist, board.intent)}


def tall(height, evidence=FIXTURE.EV_CHIP):
    return ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground')), evidence=evidence, height_mm=height)


class Clearance(unittest.TestCase):
    def test_declaration_records_the_exclusion_and_the_requirement(self):
        board = build()
        strip, cell = board.physical['exclusions']
        self.assertEqual(
            (
                strip['kind'],
                strip['side'],
                strip['maximum_height_mm'],
                strip['polygon'],
                cell['side'],
                len(cell['polygon']),
            ),
            ('enclosure', 'F', 0.8, [(52, 15.3), (78, 15.3), (78, 19), (52, 19)], 'B', 4),
        )
        self.assertEqual(
            board.intent['circuit_clearances'][0],
            dict(
                id=STRIP,
                region='display-strip',
                polygon=[[52, 15.3], [78, 15.3], [78, 19], [52, 19]],
                side='F',
                max_height_mm=0.8,
                allow={'J1': 1.0},
            ),
        )
        self.assertEqual(
            [(r['id'], r['cls'], r['check']) for r in board.intent['requirements']],
            [(BASELINE, 'unknown', 'netlist'), (STRIP, 'hard', 'netlist'), (CELL, 'hard', 'netlist')],
        )
        self.assertEqual(
            board.intent['requirements'][1]['text'],
            'display-strip: parts on F at most 0.8 mm high: parts under the cover glass',
        )
        for bad in (
            dict(),
            dict(rect=(0, 0, 1, 1), polygon=((0, 0), (1, 0), (1, 1))),
            dict(rect=(0, 0, 1, 1), allow={'X9': 1}),
        ):
            with self.assertRaises(DesignError):
                board.circuit.clearance('other', side='F', max_height_mm=1, reason='test', **bad)
        self.assertEqual(len(board.physical['exclusions']), 2)

    def test_parts_that_can_lie_in_the_region_and_where_their_height_is_from(self):
        found = rows()
        self.assertEqual(
            {id: (row['status'], row['reason']) for id, row in found.items()},
            {
                STRIP: ('pass', '4 checks hold'),
                CELL: ('pass', 'No fitted part can lie in cell.'),
                BASELINE: ('pass', 'No circuit check rests on unverified part data'),
            },
        )
        evidence = found[STRIP]['evidence']
        self.assertEqual(
            [
                (c['ref'], c['placement'], c['height_mm'], c['source'], c['limit_mm'], c['allowed'])
                for c in evidence['checks']
            ],
            [
                ('C1', 'within (50, 10) to (60, 16)', 0.5, 'package geometry: fixture drawing', 0.8, False),
                ('C3', 'not fixed', 0.5, 'package geometry: fixture drawing', 0.8, False),
                ('J1', 'at (70, 17)', 1.0, 'package geometry: fixture drawing', 1.0, True),
                ('U1', 'at (56, 17)', 0.7, 'device model', 0.8, False),
            ],
        )
        self.assertEqual(
            (
                evidence['region'],
                evidence['side'],
                evidence['max_height_mm'],
                evidence['allow'],
                evidence['devices']['U1']['fitted']['mpn'],
                evidence['devices']['U1']['claims']['mechanical'],
            ),
            ('display-strip', 'F', 0.8, {'J1': 1.0}, 'CHIP-1', 'verified'),
        )

    def test_mutations(self):
        for mutation, id, to, says, also in (
            (
                model('U1', tall((0.9, 1.0))),
                STRIP,
                'fail',
                (
                    'U1 (CHIP-1, at (56, 17), origin only) is 1 mm high (device model): 0.2 mm over the 0.8 mm of display-strip',
                ),
                (),
            ),
            (
                package('C1', 1.25),
                STRIP,
                'fail',
                (
                    'C1 (100nF, within (50, 10) to (60, 16), body from its package geometry) is 1.25 mm high (package geometry: mutation): 0.45 mm over the 0.8 mm of display-strip',
                ),
                (),
            ),
            (
                package('J1', 1.1),
                STRIP,
                'fail',
                (
                    'J1 (FFC-10, at (70, 17), body from its package geometry) is 1.1 mm high',
                    '0.1 mm over the 1 mm allowed for it in display-strip',
                ),
                (),
            ),
            (
                move('U2', 60, 17),
                STRIP,
                'fail',
                ('U2 (module, at (60, 17), body from its package geometry) is 2 mm high', '1.2 mm over'),
                (),
            ),  # a tall part moved into the region
            (
                move('U2'),
                STRIP,
                'fail',
                ('U2 (module, not fixed, body from its package geometry) is 2 mm high',),
                (),
            ),  # or no longer fixed anywhere
            (
                to_side('U3', 'F'),
                STRIP,
                'fail',
                ('U3 (inductor, at (60, 17), body from its package geometry) is 1.5 mm high', '0.7 mm over'),
                (),
            ),  # the other side
            (
                move('U3', 45, 5),
                CELL,
                'fail',
                (
                    'U3 (inductor, at (45, 5), body from its package geometry) is 1.5 mm high',
                    '0.5 mm over the 1 mm of cell',
                ),
                (),
            ),
            (
                package('C1'),
                STRIP,
                'unverified',
                (
                    'C1 (within (50, 10) to (60, 16), body from its package geometry) can lie in display-strip and has no height: give its device model '
                    "height_mm=(nominal, maximum) with mechanical evidence, or declare board.geometry('C1', PackageGeometry(..., height_mm=...))",
                ),
                (BASELINE,),
            ),
            (
                move('C2', 53, 16),
                STRIP,
                'unverified',
                ('C2 (at (53, 16), origin only) can lie in display-strip and has no height',),
                (BASELINE,),
            ),
            (
                strip_evidence('U1', 'mechanical'),
                STRIP,
                'unverified',
                ('U1: mechanical not checked for CHIP-1',),
                (BASELINE,),
            ),
            (
                refit('U1', mpn='OTHER'),
                STRIP,
                'unverified',
                ('U1: fitted OTHER; evidence is for CHIP-1: re-review', 'evidence.also(...)'),
                (BASELINE,),
            ),
            (
                model('U1', tall((0.6, 0.7), None)),
                STRIP,
                'unverified',
                ('U1: the device model has no evidence: give the device evidence=Evidence(...)',),
                (BASELINE,),
            ),
            (
                model('U1'),
                STRIP,
                'unverified',
                ('U1 (at (56, 17), origin only) can lie in display-strip and has no height',),
                (BASELINE,),
            ),
        ):
            with self.subTest(says=says):
                flips(self, build, mutation, id, to=to, says=says, also=also)

    def test_what_leaves_a_tall_part_out(self):
        high = package('C1', 1.25)
        self.assertEqual(rows(high)[STRIP]['status'], 'fail')
        for cure in (
            move('C1', 40, 17),
            to_side('C1', 'B'),
            remove('C1'),
            move('C1', 52, 14.2),
        ):  # outside, the other side, unfitted, its body just off the edge
            self.assertEqual(rows(high, cure)[STRIP]['status'], 'pass')
        self.assertEqual(rows(high, move('C1', 52, 14.3))[STRIP]['status'], 'fail')  # the edge of the region is in it
        self.assertEqual(
            rows(move('U3', 41.5, 11))[CELL]['status'], 'pass'
        )  # inside the bounds of the polygon, outside the polygon
        self.assertEqual(rows(move('U3', 46, 11))[CELL]['status'], 'fail')
        # a body off its origin: the rotation decides whether it reaches into the strip
        long = lambda netlist: _mutation(
            lambda n: n.parts['C1'].update(body=dict(box=(0, -0.5, 4, 0.5), source='package body'))
        )(package('C1', 1.25)(netlist))
        self.assertEqual(
            [rows(long, move('C1', 56, 12, angle))[STRIP]['status'] for angle in (0, 90, 270, 45)],
            ['pass', 'pass', 'fail', 'fail'],
        )

    def test_allowance_and_which_height_counts(self):
        row = rows(allow=False)[STRIP]
        self.assertEqual(
            (row['status'], row['reason']),
            (
                'fail',
                'J1 (FFC-10, at (70, 17), body from its package geometry) is 1 mm high (package geometry: fixture drawing): 0.2 mm over the 0.8 mm of display-strip.',
            ),
        )
        check = row['evidence']['checks'][2]
        self.assertEqual(
            {k: check[k] for k in ('ref', 'region', 'side', 'height_mm', 'limit_mm', 'allowed', 'excess_mm')},
            dict(ref='J1', region='display-strip', side='F', height_mm=1.0, limit_mm=0.8, allowed=False, excess_mm=0.2),
        )
        self.assertEqual(row['evidence']['devices']['J1']['fitted']['mpn'], 'FFC-10')
        # a device height on an unverified mechanical claim gives way to a declared package height; over the limit it fails whatever the evidence
        self.assertEqual(
            rows(strip_evidence('U1', 'mechanical'), package('U1', 0.75))[STRIP]['evidence']['checks'][3]['source'],
            'package geometry: mutation',
        )
        self.assertEqual(rows(model('U1', tall((0.6, 0.7))), package('U1', 2.0))[STRIP]['status'], 'pass')
        self.assertEqual(rows(model('U1', tall((0.9, 1.0), None)))[STRIP]['status'], 'fail')

    def test_compiled_rows_and_report(self):
        with mock.patch.dict(
            os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}
        ):
            data = compile_design('circuit_clearance_fixture', {}, project=PROJECT.root)[0]
        self.assertEqual(
            [(e['kind'], e['side'], e['height_nm']) for e in data['exclusions']],
            [('enclosure', 'F', 800000), ('enclosure', 'B', 1000000)],
        )
        recorded = {row['id']: row for row in json.loads(data['intent_json'])['annotation_findings']}
        source = {row['id']: row for row in json.loads(json.dumps(build().circuit_report()))}
        self.assertEqual(recorded, source)
        again = {row['id']: row for row in circuit.findings(data)}
        extents = lambda found: [(c['ref'], c['extent']) for c in found[STRIP]['evidence']['checks']]
        self.assertEqual(again[STRIP]['evidence']['netlist']['stage'], 'compiled')
        self.assertEqual(
            (extents(source), extents(again)),
            (
                [('C1', 'package body'), ('C3', 'package body'), ('J1', 'package body'), ('U1', 'origin')],
                [('C1', 'package body'), ('C3', 'package body'), ('J1', 'package body'), ('U1', 'courtyard')],
            ),
        )
        self.assertEqual(
            [dict(c, extent=None) for c in again[STRIP]['evidence']['checks']],
            [dict(c, extent=None) for c in source[STRIP]['evidence']['checks']],
        )
        # the compiled courtyard (1.6 mm around the origin) reaches into the strip from a pose whose origin lies outside it
        near = lambda netlist: move('U1', 56, 13.8)(model('U1', tall((0.9, 1.0)))(netlist))
        self.assertEqual(rows(near)[STRIP]['status'], 'pass')
        self.assertIn(
            'U1 (CHIP-1, at (56, 13.8), body from its courtyard) is 1 mm high',
            circuit.evaluate(near(circuit.netlists(data)[0]), build().intent)[0]['reason'],
        )
        self.assertEqual(flips(self, lambda: data, package('C1', 1.25), STRIP, to='fail', says=('0.45 mm over',)), [0])
        found = report.collect(build(allow=False))
        self.assertEqual(
            found['clearances'],
            {
                'circuit_clearance_fixture': [
                    dict(
                        region='display-strip',
                        part='C1',
                        side='F',
                        placement='within (50, 10) to (60, 16)',
                        extent='package body',
                        height_mm=0.5,
                        source='package geometry: fixture drawing',
                        limit_mm=0.8,
                        excess_mm='',
                        status='pass',
                    ),
                    dict(
                        region='display-strip',
                        part='C3',
                        side='F',
                        placement='not fixed',
                        extent='package body',
                        height_mm=0.5,
                        source='package geometry: fixture drawing',
                        limit_mm=0.8,
                        excess_mm='',
                        status='pass',
                    ),
                    dict(
                        region='display-strip',
                        part='J1',
                        side='F',
                        placement='at (70, 17)',
                        extent='package body',
                        height_mm=1.0,
                        source='package geometry: fixture drawing',
                        limit_mm=0.8,
                        excess_mm=0.2,
                        status='fail',
                    ),
                    dict(
                        region='display-strip',
                        part='U1',
                        side='F',
                        placement='at (56, 17)',
                        extent='origin',
                        height_mm=0.7,
                        source='device model',
                        limit_mm=0.8,
                        excess_mm='',
                        status='pass',
                    ),
                ]
            },
        )
        self.assertEqual((found['summary']['blocking'], [c['id'] for c in found['conflicts']]), ([STRIP], [STRIP]))
        self.assertIn(
            '## clearances\n\n| region | part | side | placement | extent | height_mm | source | limit_mm | excess_mm | status |',
            report.markdown(found),
        )


if __name__ == '__main__':
    unittest.main()
