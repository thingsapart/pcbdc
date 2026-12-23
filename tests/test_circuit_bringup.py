# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The first-power-on sheet (pcbdc/circuit/bringup.py): ranges from the solve, probe pads by the stated rule, "not
established" where a row is unverified, failing rows first, the checklist, determinism and the command line, on a
board built here and on the mode fixture."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc.board import At, Board, Pin
from pcbdc.circuit import Evidence, bringup, connector, ic, port, report, resistor
from pcbdc.circuit.__main__ import main
from pcbdc.circuit.report import Rows
from pcbdc.functions import Part
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
REVIEWED = dict(source='datasheet: pinning and limits', reviewed='fixture', checked=('pads', 'electrical'))
EV = {mpn: Evidence('Maker', mpn, 'fixture', **REVIEWED) for mpn in ('RES-1', 'TP-1', 'IC-1')}
RES = Part('RES-1', 'Interop:Quad', (1, 2), untyped=(1, 2), device=resistor(ohms=10e3, tol=0.01, evidence=EV['RES-1']))
TP = Part('TP-1', 'Interop:Quad', (1,), untyped=(1,), device=connector((1,), evidence=EV['TP-1']))
IC = Part(
    'IC-1',
    'Interop:Bus3',
    (1, 2, 3),
    untyped=(1, 2, 3),
    device=ic(
        dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), en=port(3, 'input', supply='vdd', leak_ua=1)),
        evidence=EV['IC-1'],
    ),
)  # its en port states no vih: an enabled expectation on it is unverified
MID, ENABLE, STRICT = (
    'circuit:mode:powered:level:MID',
    'circuit:mode:enable:enabled:U1',
    'circuit:mode:strict:level:MID',
)


def build(modes=True):
    """VIN -> R10 -> MID -> R2 -> GND with a test point TP1 and an enable input on MID; modes: a passing level, an
    unverified enable, a failing bound. Without modes: one failing and one unverified access row."""
    b = Board('bench', 30, 30, 2, root='.')
    n = {k: b.net(k) for k in ('VIN', 'GND', 'MID', 'LOW')}
    spots = iter(At(3 + 3 * i, 5) for i in range(12))

    def add(part, ref, *nets):
        b.add(part, ref, next(spots), 'm').pins(**{str(i): net for i, net in enumerate(nets, 1)})
        b.sourcing(ref, manufacturer='Maker', mpn=part.value)

    add(RES, 'R10', n['VIN'], n['MID'])
    add(RES, 'R2', n['MID'], n['GND'])
    add(TP, 'TP1', n['MID'])
    add(IC, 'U1', n['VIN'], n['GND'], n['MID'])
    b.rail(n['VIN'])
    if modes:
        m = b.circuit.mode('powered', reason='bench supply on VIN').rail(n['VIN'], 5.0).rail(n['GND'], 0)
        m.expect.level(n['MID'], above=2.0)
        e = b.circuit.mode('enable').rail(n['VIN'], 5.0, tol=0.05).rail(n['GND'], 0).release('U1.en')
        e.expect.enabled('U1')
        b.circuit.mode('strict').rail(n['VIN'], 5.0).rail(n['GND'], 0).expect.level(n['MID'], below=1.0)
    else:
        part = b.part('X1', 'LED', 'Interop:Quad', {'A': Pin('1'), 'K': Pin('2')}, next(spots), 'm')
        part.pins(A=n['LOW'], K=n['GND'])
        b.expect.test_access(net=n['LOW'])  # X1 has no model: it may be the test pad
        b.expect.test_access(net=n['VIN'])  # nothing there can be
    return b


def lines(sheet, mode):
    return {line['node']: line for m in sheet['modes'] if m['mode'] == mode for line in m['measurements']}


class Sheet(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sheet = bringup.collect(build())
        cls.text = bringup.markdown(cls.sheet)

    def test_modes_in_declared_order_with_their_setup(self):
        self.assertEqual([m['mode'] for m in self.sheet['modes']], ['powered', 'enable', 'strict'])
        enable = self.sheet['modes'][1]
        self.assertEqual(enable['setup'], ['Rails: VIN at 5 V ±5 %, GND at 0 V', 'Released (high impedance): U1.en'])

    def test_a_solved_node_has_its_range_and_probes_by_the_rule(self):
        line = lines(self.sheet, 'powered')['MID']
        # 5 V over two 10k at 1 %: 2.5 +- 0.025 V, and U1.en leaks +-1 uA into 5 kohm: +-0.005 V. The test point first,
        # then a two-pad part
        self.assertEqual(
            (line['expected'], line['basis'], line['probe'], line['backs'], line['measured']),
            (dict(low=2.47, high=2.53, unit='V'), 'solved', ['TP1.1', 'R2.1'], [MID], ''),
        )
        self.assertIn('| `MID` | TP1.1, R2.1 | 2.47 to 2.53 V | solved |', self.text)
        rails = lines(self.sheet, 'enable')
        self.assertEqual(
            (rails['VIN']['expected'], rails['VIN']['basis'], rails['VIN']['probe']),
            (dict(low=4.75, high=5.25, unit='V'), 'stated by the mode', ['R10.1', 'U1.1']),
        )  # natural order: R10 before U1, and the two-pad part before the three-pad one

    def test_a_node_on_unverified_data_is_not_established(self):
        line = lines(self.sheet, 'enable')['MID']
        self.assertEqual((line['expected'], line['basis'], line['backs']), (None, 'not established', [ENABLE]))
        self.assertIn('vih is not stated', line['missing'])
        row = next(r for r in self.text.splitlines() if ENABLE in r and r.startswith('| `MID`'))
        self.assertIn('not established: measure and record (U1.en: vih is not stated', row)
        self.assertNotRegex(row.split('|')[3], r'\d V')

    def test_failing_rows_lead_and_unverified_rows_close(self):
        self.assertEqual([item['id'] for item in self.sheet['blocking']], [STRICT])
        head, rest = self.text.split('## Do not power before resolving', 1)
        self.assertNotIn('## 1. Mode', head)
        self.assertIn(f'- `{STRICT}`, hard: MID is', rest.split('## 1. Mode')[0])
        self.assertEqual(lines(self.sheet, 'strict')['MID']['basis'], f'solved; fails: {STRICT}')
        checklist = self.text.split('## To establish on the bench', 1)[1]
        self.assertIn(f'- [ ] `{ENABLE}`, hard: U1.en: vih is not stated: state vih=', checklist)
        self.assertEqual([item['id'] for item in self.sheet['establish']], [ENABLE, 'circuit:part-evidence'])

    def test_the_sheet_is_the_same_on_a_second_run(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            bringup.write(build(), a)
            bringup.write(build(), b)
            for name in ('first-power-on.md', 'first-power-on.json'):
                self.assertEqual((Path(a) / name).read_text(), (Path(b) / name).read_text())
            self.assertEqual(json.loads((Path(a) / 'first-power-on.json').read_text())['schema'], bringup.SCHEMA)

    def test_a_board_without_modes_still_lists_what_blocks_and_the_checklist(self):
        sheet = bringup.collect(build(modes=False))
        text = bringup.markdown(sheet)
        self.assertEqual(sheet['modes'], [])
        self.assertIn('No operating mode is declared', text)
        self.assertEqual([i['id'] for i in sheet['blocking']], ['circuit:test-access:VIN'])
        self.assertIn('- [ ] `circuit:test-access:LOW`, hard: X1 has a pad on LOW and no device model', text)

    def test_row_sources_without_a_netlist_name_no_probe(self):
        rows = bringup.collect(build()).get('modes')
        plain = Rows('plain', report.collect(build())['contracts'])
        sheet = bringup.collect(plain)
        self.assertEqual(len(sheet['modes']), len(rows))
        self.assertEqual({line['probe'] == [] for m in sheet['modes'] for line in m['measurements']}, {True})


class Command(unittest.TestCase):
    def test_bringup_option_writes_the_sheet_beside_the_report(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'PCBDC_PROJECT': str(PROJECT.root)}):
            with mock.patch('builtins.print'):
                self.assertEqual(main(['circuit_mode_fixture', '--bringup', tmp]), 0)
            text = (Path(tmp) / 'first-power-on.md').read_text()
        self.assertTrue(text.startswith('# First power-on: circuit_mode_fixture\n'))
        self.assertIn('| `SRC_EN` | R2.2, Q1.3 | 0.001 V | solved | `circuit:mode:reset:level:SRC_EN` |  |', text)
        self.assertIn('| `Q1` | Q1.1, Q1.2, Q1.3 | on | solved |', text)
        self.assertIn('- [ ] `circuit:mode:reset:preconditions`, unknown: Mode reset rests on preconditions', text)


if __name__ == '__main__':
    unittest.main()
