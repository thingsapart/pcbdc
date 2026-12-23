# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The coverage inventory of the circuit report (pcbdc/circuit/report.py, Part 2): what the circuit checks look at,
on boards built here, and that it never changes rows, counts, blocking or the compiled intent."""

import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import circuit, cli
from pcbdc.board import At, Board, PowerRail
from pcbdc.circuit import Evidence, ic, port
from pcbdc.circuit.report import collect, coverage, coverage_line, headline, markdown, unchecked
from pcbdc.functions import Part
from pcbdc.project import Project

ROOT = Path(__file__).parent / 'project'
EV = Evidence('Maker', 'MCU-1', 'fixture', source='MCU-1 datasheet: pinning', reviewed='test', checked=('pads',))


def chip(mpn, evidence=None):
    device = ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), io=port(3, 'input')), evidence=evidence)
    return Part(mpn, 'Fixture:X', (1, 2, 3), untyped=(1, 2, 3), device=device)


def two(value, kind=None):
    return Part(value, 'Fixture:Y', (1, 2), untyped=(1, 2), **({'kind': kind} if kind else {}))


def board(declare=True):
    """U1 and U2 modelled (U2 without evidence), J1 unmodelled, R1 and C1 plain; TP1 inert. With declare: U1 is
    decoupled, so its supply 3V3 is covered and 5V is not."""
    b = Board('coverage-fixture', layers=2)
    n = {name: b.net(name) for name in ('3V3', '5V', 'GND', 'IO')}
    spot = iter(At(10 * i, 0) for i in range(8))
    b.add(chip('MCU-1', EV), 'U1', next(spot), 'x').pins(**{'1': n['3V3'], '2': n['GND'], '3': n['IO']})
    b.add(chip('BUF-1'), 'U2', next(spot), 'x').pins(**{'1': n['5V'], '2': n['GND'], '3': n['IO']})
    b.add(two('header'), 'J1', next(spot), 'x').pins(**{'1': n['5V'], '2': n['GND']})
    b.add(two('10k', 'resistor'), 'R1', next(spot), 'x').pins(**{'1': n['3V3'], '2': n['IO']})
    b.add(two('100nF', 'capacitor'), 'C1', next(spot), 'x').pins(**{'1': n['3V3'], '2': n['GND']})
    b.add(Part('pad', 'Fixture:Z', (1,), untyped=(1,)), 'TP1', next(spot), 'x').pins(**{'1': n['IO']})
    b.sourcing('U1', manufacturer='Maker', mpn='MCU-1')
    if declare:
        b.expect.decoupled(device='U1')
    return b


def by_area(lines):
    return {line['area']: line for line in lines}


class NotDeclared(unittest.TestCase):
    def test_a_board_without_declarations_says_it_was_not_checked(self):
        b = board(declare=False)
        lines = by_area(coverage(b))
        self.assertEqual((lines['models']['covered'], lines['models']['total'], lines['models']['missing']),
                         (4, 5, ['J1']))  # fmt: skip
        self.assertEqual(lines['modes']['status'], 'unchecked')
        self.assertEqual(lines['used']['status'], 'unchecked')
        self.assertEqual(coverage_line(b, coverage(b)),
                         'circuit not checked: no circuit declarations; 5 parts carrying current, 4 with a device model')  # fmt: skip
        text = markdown(collect(b))
        self.assertIn('**Circuit not checked.** Nothing is declared, so no row was evaluated: 5 parts carrying '
                      'current, 4 with a device model. See Coverage.', text)  # fmt: skip
        self.assertNotIn('No hard row blocks', text)
        self.assertIn('## Coverage', text)


class Partly(unittest.TestCase):
    def test_counts_and_what_is_missing(self):
        lines = by_area(coverage(board()))
        found = {
            area: (line['covered'], line['total'], line['status'], line['missing']) for area, line in lines.items()
        }
        self.assertEqual(
            found,
            {
                'models': (4, 5, 'partial', ['J1']),  # TP1 carries no current; R1 and C1 have their plain models
                'evidence': (1, 2, 'partial', ['U2']),  # plain models have nothing to review
                'used': (1, 2, 'partial', ['U2']),
                'supplies': (1, 2, 'partial', ['5V']),
                'modes': (0, 0, 'unchecked', []),
                'analyses': (0, 0, 'none', []),
                'needs': (0, 2, 'unchecked', ['U1', 'U2']),
                'critical_nets': (0, 0, 'none', []),  # no switch, feedback or crystal pad
                'backfeed': (0, 0, 'none', []),  # no power source declared
                'signal_paths': (0, 0, 'none', []),  # no declared pair or signal class
                'exposed': (0, 0, 'none', []),  # no connector model
                'source_states': (0, 0, 'none', []),  # no power source
                'bypasses': (0, 0, 'none', []),  # no reverse-polarity protection
                'clamps': (0, 0, 'none', []),
                'ground_pads': (0, 0, 'none', []),  # no plane
            },
        )
        self.assertTrue(lines['needs']['informational'])
        self.assertEqual(lines['supplies']['remedy'][:8], 'declare ')
        self.assertEqual(lines['models']['remedy'][:7], 'give ea')
        self.assertEqual(lines['analyses']['remedy'], '')

    def test_headline_and_unchecked(self):
        b = board()
        lines = coverage(b)
        self.assertEqual(headline(lines), 'models 4/5, evidence 1/2, used 1/2, supplies 1/2, modes 0 (unchecked)')
        self.assertEqual(unchecked(lines), ['modes'])  # needs is informational
        self.assertEqual(coverage_line(b, lines), 'circuit coverage: ' + headline(lines))

    def test_the_report_carries_coverage_and_names_unchecked_areas(self):
        data = collect(board())
        self.assertEqual(data['coverage']['coverage-fixture'], coverage(board()))
        text = markdown(data)
        self.assertIn('Unchecked: modes (see Coverage).', text)
        self.assertLess(text.index('## Coverage'), text.index('## Contracts'))
        self.assertIn('| supplies: nets on a supply port', text)
        self.assertNotIn('| analyses:', text)  # nothing to cover is not shown


class Fully(unittest.TestCase):
    def test_the_mode_fixture_is_fully_covered(self):
        b = Project.open(ROOT).module('circuit_mode_fixture').build()
        lines = coverage(b)
        self.assertEqual(unchecked(lines), [])
        self.assertEqual(
            {line['area']: line['status'] for line in lines if not line.get('informational')},
            dict(models='covered', evidence='covered', used='covered', supplies='covered', modes='covered',
                 analyses='none', critical_nets='none', backfeed='none', signal_paths='none', exposed='none',
                 source_states='none', bypasses='none', clamps='none', ground_pads='none'),
        )  # fmt: skip
        self.assertEqual(headline(lines), 'models 12/12, evidence 8/8, used 8/8, supplies 1/1, modes 4/4')


class CriticalNets(unittest.TestCase):
    def converter(self):
        """A buck (switch node SW, feedback FB) on rail 5V, a crystal on XIN/XOUT; SW is classified."""
        b = Board('critical-nets-fixture', layers=2)
        n = {name: b.net(name) for name in ('VIN', '5V', 'SW', 'FB', 'GND', 'XIN', 'XOUT')}
        spot = iter(At(10 * i, 0) for i in range(8))
        buck = circuit.switching_supply(topology='buck', vin='1', gnd='2', sw='3', fb='4', vref_v=0.8, vref_tol=0.02)
        b.add(Part('BUCK-1', 'Fixture:X', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=buck), 'U1', next(spot),
              'x').pins(**{'1': n['VIN'], '2': n['GND'], '3': n['SW'], '4': n['FB']})  # fmt: skip
        b.add(two('10uH'), 'L1', next(spot), 'x').pins(**{'1': n['SW'], '2': n['5V']})
        b.add(Part('XTAL', 'Fixture:Y', (1, 2), untyped=(1, 2), device=circuit.crystal()), 'Y1', next(spot),
              'x').pins(**{'1': n['XIN'], '2': n['XOUT']})  # fmt: skip
        b.rail(n['VIN'], n['5V'], n['GND'])
        return b, n

    def test_role_pads_need_a_class(self):
        b, n = self.converter()
        line = by_area(coverage(b))['critical_nets']
        self.assertEqual((line['covered'], line['total'], line['status']), (0, 4, 'unchecked'))
        self.assertEqual(sorted(line['missing']), ['FB', 'SW', 'XIN', 'XOUT'])
        self.assertIn('board.net_class', line['remedy'])
        b.net_class(n['SW'], 'switch_node', max_vias=0, reason='t')
        line = by_area(coverage(b))['critical_nets']
        self.assertEqual((line['covered'], line['status']), (1, 'partial'))
        self.assertNotIn('SW', line['missing'])

    def test_a_classified_net_off_any_role_pad_is_not_counted(self):
        b, n = self.converter()
        b.net_class(n['5V'], 'high_current', max_vias=2, reason='t')
        self.assertEqual(by_area(coverage(b))['critical_nets']['covered'], 0)


class Backfeed(unittest.TestCase):
    def supply(self, header=True):
        """USB in at J1 (a power source on VBUS), a diode to 5V, an output header J2 on 5V and GND (a connector
        model; header=False: no model)."""
        b = Board('backfeed-fixture', layers=2)
        n = dict(VBUS=b.net('VBUS', rail=PowerRail(5.0, 4.75, 5.25)), GND=b.net('GND'))
        n['5V'] = b.net('5V', rail=PowerRail(4.7, 4.4, 5.0))
        spot = iter(At(10 * i, 0) for i in range(4))
        b.add(two('USB'), 'J1', next(spot), 'x').pins(**{'1': n['VBUS'], '2': n['GND']})
        b.add(two('D', 'diode'), 'D1', next(spot), 'x').pins(**{'1': n['VBUS'], '2': n['5V']})
        model = dict(device=circuit.connector((1, 2))) if header else {}
        b.add(Part('HDR', 'Fixture:Y', (1, 2), untyped=(1, 2), **model), 'J2', next(spot),
              'x').pins(**{'1': n['5V'], '2': n['GND']})  # fmt: skip
        b.device('D1', circuit.diode(a=1, k=2))
        b.rail(n['VBUS'], n['5V'], n['GND'])
        b.power_source('J1.1', volts=5.0, capacity_a=1.0, name='usb')
        return b, n

    def test_a_driven_rail_needs_a_check_into_each_source(self):
        b, n = self.supply()
        line = by_area(coverage(b))['backfeed']
        self.assertEqual((line['total'], line['status'], line['missing']), (1, 'unchecked', ['5V->VBUS']))
        self.assertIn('via_rails=True', line['remedy'])
        b.expect.no_path(n['5V'], n['VBUS'], via_rails=True)
        self.assertEqual(by_area(coverage(b))['backfeed']['status'], 'covered')

    def test_a_board_with_one_source_and_no_connector_model_has_nothing_to_cover(self):
        b, n = self.supply(header=False)
        self.assertEqual(by_area(coverage(b))['backfeed']['status'], 'none')


class GroundPads(unittest.TestCase):
    def chip(self, plane=True):
        """A chip with two ground pads and a supply pad."""
        b = Board('ground-fixture', layers=2)
        n = {name: b.net(name) for name in ('3V3', 'GND')}
        model = circuit.ic(dict(vdd=circuit.port(1, 'supply'), gnd=circuit.port((2, 3), 'ground')))
        b.add(Part('MCU-1', 'Fixture:X', (1, 2, 3), untyped=(1, 2, 3), device=model), 'U1', At(0, 0),
              'x').pins(**{'1': n['3V3'], '2': n['GND'], '3': n['GND']})  # fmt: skip
        b.rail(n['3V3'], n['GND'])
        if plane:
            b.plane(n['GND'], layer='B.Cu')
        return b

    def test_each_ground_pad_over_a_plane_needs_a_plane_path(self):
        b = self.chip()
        line = by_area(coverage(b))['ground_pads']
        self.assertEqual((line['total'], line['status'], line['missing']), (2, 'unchecked', ['U1.2', 'U1.3']))
        self.assertIn('board.plane_path', line['remedy'])
        b.plane_path('U1.3', min_vias=4, min_width_mm=0.3, reason='t')
        line = by_area(coverage(b))['ground_pads']
        self.assertEqual((line['status'], line['missing']), ('partial', ['U1.2']))

    def test_without_a_plane_there_is_nothing_to_reach(self):
        self.assertEqual(by_area(coverage(self.chip(plane=False)))['ground_pads']['status'], 'none')


class Inventory(unittest.TestCase):
    def test_coverage_changes_no_row_count_blocking_or_intent(self):
        b = board()
        intent, rows = json.dumps(b.intent, sort_keys=True), circuit.findings(b)
        data = collect(b)
        self.assertEqual(json.dumps(b.intent, sort_keys=True), intent)
        self.assertEqual([(r['id'], r['status']) for r in data['contracts']], [(r['id'], r['status']) for r in rows])
        self.assertEqual(
            data['summary'],
            dict(
                **{s: sum(r['status'] == s for r in rows) for s in ('pass', 'fail', 'unverified')},
                blocking=[r['id'] for r in data['contracts'] if r['cls'] == 'hard' and r['status'] != 'pass'],
            ),
        )
        self.assertFalse(any(r['id'].startswith('coverage') for r in rows))

    def test_check_prints_coverage_and_fails_unchecked_only_when_asked(self):
        def run(*argv):
            text = io.StringIO()
            with mock.patch.dict(os.environ), contextlib.redirect_stdout(text):
                return cli.main(['--project', str(ROOT), 'check', *argv, 'circuit_families_fixture']), text.getvalue()

        status, out = run()
        self.assertEqual(status, 0, out)
        self.assertIn('circuit_families_fixture: circuit coverage: models ', out)
        self.assertIn('modes 0 (unchecked)', out)
        status, out = run('--fail-unchecked')
        self.assertEqual(status, 1, out)
        self.assertIn('circuit_families_fixture: failed, circuit coverage unchecked', out)

    def test_named_areas_can_be_required(self):
        def run(area):
            text = io.StringIO()
            with mock.patch.dict(os.environ), contextlib.redirect_stdout(text):
                status = cli.main(
                    ['--project', str(ROOT), 'check', 'circuit_families_fixture', '--require-covered', area]
                )
            return status, text.getvalue()

        lines = by_area(coverage(Project.open(ROOT).module('circuit_families_fixture').build()))
        short = next(a for a, line in lines.items() if line['missing'] and not line.get('informational'))
        status, out = run(short)
        self.assertEqual(status, 1, out)
        self.assertIn(f'uncovered {short}: {lines[short]["missing"][0]}', out)
        self.assertIn(f'failed, circuit coverage incomplete: {short}', out)
        full = next(a for a, line in lines.items() if not line['missing'])
        self.assertEqual(run(full)[0], 0)
        self.assertEqual(run('typo')[0], 2)


if __name__ == '__main__':
    unittest.main()
