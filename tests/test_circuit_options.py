# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Build options, jumpers, lands, part behaviours, conditions, check points and crossings (pcbdc/circuit: options,
devices, kinds.configuration, modes; docs/circuit/internals.md 10, 11) on the option fixture, against hand-calculated
dividers and crossing temperatures."""

import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import DesignError
from pcbdc.circuit import Graph, behaviour, beta, diode, linear, reading, report, resistor, table, tempco, thermistor
from pcbdc.circuit.devices import Unknown, at
from pcbdc.circuit.graph import Netlist, part
from pcbdc.circuit.options import Substitute, configure, sweep
from pcbdc.circuit.solve import solve
from pcbdc.circuit.system import System
from pcbdc.circuit.testing import flips, option, set_value
from pcbdc.compiler import compile_design
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_option_fixture')
build = FIXTURE.build
CROSSINGS, POINTS = 'circuit:mode:charge:crossings:ntc', 'circuit:mode:charge:points:ntc'
DELIVERED, EXCLUSIVE = 'circuit:mode:charge:points:delivered@as-delivered', 'circuit:exclusive:SJ_FIX+J_NTC'
B3950_ON_B3435, FIXED_NTC = 'circuit:option:b3950-bridges-b3435-part', 'circuit:option:fixed-with-ntc'
THRESHOLDS = {name: typ for name, (_, typ, _) in FIXTURE.THRESHOLDS.items()}
RAILS = {'REGN': [5.0, 0.0], 'GND': [0, 0.0]}


def par(*ohms):
    return 1 / sum(1 / r for r in ohms)


def crossing(share, top, bottom, beta):
    """°C at which TS is `share` of REGN: top over (bottom parallel to a 10k NTC of this beta)."""
    low = share * top / (1 - share)
    ntc = 1 / (1 / low - 1 / bottom)
    return 1 / (1 / 298.15 + math.log(ntc / 10e3) / beta) - 273.15


HAND = {  # option: (top, bottom without the NTC, beta of the NTC)
    'ntc-b3435': (5.1e3, 27e3, 3435),
    'ntc-b3950': (par(5.1e3, 27e3), par(27e3, 56e3), 3950),
    'b3950-bridges-b3435-part': (par(5.1e3, 27e3), par(27e3, 56e3), 3435),
}


def rows(board=None, **options):
    return {row['id']: row for row in circuit.findings(board or build(), **options)}


def in_option(name, board=None):
    """The rows of the board in one option, as evaluate() gives them before combining."""
    board = board or build()
    netlist = board.circuit.netlist()
    return {row['id']: row for row in circuit.evaluate(configure(netlist, netlist.options.get(name)), board.intent)}


def share_at(name, celsius):
    """TS over REGN at the nominal corner, in an option, at a temperature."""
    netlist = build().circuit.netlist()
    found = solve(
        Graph(configure(netlist, netlist.options.get(name))),
        dict(name='t', rails=RAILS, ports={}, states={}, conditions=dict(temperature_c=celsius)),
        ['TS'],
    )
    return found['samples'][0]['volts']['TS'] / 5.0


class Hand(unittest.TestCase):
    def test_divider_of_each_option(self):
        self.assertAlmostEqual(share_at('as-delivered', 25), 27 / 32.1, 9)  # 84 % of REGN
        self.assertAlmostEqual(
            share_at('no-thermistor', 25), par(27, 10) / (5.1 + par(27, 10)), 6
        )  # 58.9 %; a closed jumper is 1 mohm
        self.assertAlmostEqual(share_at('ntc-b3435', 25), par(27, 10) / (5.1 + par(27, 10)), 9)
        self.assertAlmostEqual(share_at('ntc-b3950', 25), par(27, 56, 10) / (par(5.1, 27) + par(27, 56, 10)), 6)
        found = rows()
        self.assertEqual(found['circuit:divider:TS@as-delivered']['evidence']['checks'][2]['value'], 0.841121)
        self.assertEqual(found['circuit:divider:TS@no-thermistor']['evidence']['checks'][2]['value'], 0.58862)

    def test_crossing_temperatures_of_each_option(self):
        for name, (top, bottom, beta) in HAND.items():
            checks = in_option(name)[CROSSINGS]['evidence']['checks']
            self.assertEqual([c['threshold'] for c in checks[1:]], ['cold', 'warm', 'hot'])
            for check in checks[1:]:
                self.assertAlmostEqual(
                    check['at'],
                    crossing(THRESHOLDS[check['threshold']], top, bottom, beta),
                    delta=0.02,
                    msg=(name, check),
                )
                self.assertLess(check['span'][0], check['at'])  # the tolerance corners lie around it
                self.assertGreater(check['span'][1], check['at'])
        figures = rows()[CROSSINGS]['evidence']['options']
        self.assertEqual(
            figures['ntc-b3435']['figures'], 'cold -0.7 (-3.1..1.5); warm 44.8 (43.2..46.5); hot 60.2 (58.3..62.1)'
        )
        self.assertEqual(
            figures['ntc-b3950']['figures'], 'cold -0.4 (-3.2..2.2); warm 45.3 (43.8..46.8); hot 59.1 (57.5..60.9)'
        )
        self.assertEqual(
            figures['b3950-bridges-b3435-part']['figures'],
            'cold -3.8 (-7..-0.9); warm 48.6 (46.9..50.4); hot 64.9 (63..67)',
        )

    def test_points_against_hand_calculation(self):
        table = {p['at']: p for p in in_option('ntc-b3435')[POINTS]['evidence']['checks'][0]['table']}
        r50 = 10e3 * math.exp(3435 * (1 / 323.15 - 1 / 298.15))
        share = par(27e3, r50) / (5.1e3 + par(27e3, r50))
        self.assertEqual(
            (table['50']['read'], table['50']['expected'], table['50']['status']), ('warm', 'warm', 'pass')
        )
        self.assertTrue(table['50']['value'].startswith(f'{share * 100:.4g} %'), table['50']['value'])
        self.assertEqual(table['-8']['margin'], '+1.8 %')


class Behaviours(unittest.TestCase):
    def test_helpers(self):
        ntc = beta(10e3, 3435, tol=0.01, b_tol=0.01)
        low, nominal, high = at(ntc, dict(temperature_c=0))
        self.assertAlmostEqual(nominal, 10e3 * math.exp(3435 * (1 / 273.15 - 1 / 298.15)), 6)
        self.assertAlmostEqual(low, 9.9e3 * math.exp(3435 * 0.99 * (1 / 273.15 - 1 / 298.15)), 6)
        with self.assertRaisesRegex(Unknown, 'B-value estimate is valid for temperature_c -40..125, not 130'):
            at(ntc, dict(temperature_c=130))
        rt = table({0: 27.5e3, 25: (9.8e3, 10e3, 10.2e3), 50: 4.1e3}, tol=0.02)
        for found, stated in zip(at(rt, dict(temperature_c=25)), (9.8e3, 10e3, 10.2e3)):
            self.assertAlmostEqual(found, stated, 6)
        self.assertEqual(rt['basis'], 'datasheet table')
        self.assertAlmostEqual(at(tempco(1.25, -50), dict(temperature_c=85))[1], 1.25 * (1 - 50e-6 * 60), 12)
        self.assertEqual(
            tuple(round(v, 9) for v in at(linear(0.65, -2e-3, spread=0.05), dict(temperature_c=75))), (0.5, 0.55, 0.6)
        )
        sampled = behaviour(lambda x: 100.0 + x, depends='position', at=(0, 50, 100))
        self.assertEqual((sampled['basis'], at(sampled, dict(position=25))[1]), ('function sampled at 3 points', 125.0))
        self.assertEqual(
            json.loads(json.dumps(thermistor(r25=10e3, beta=3435).to_dict()))['props']['ohms']['behaviour'], 'beta'
        )
        with self.assertRaisesRegex(Unknown, 'light_lux is not stated'):
            at(table({1: 200e3, 100: 5e3}, depends='light_lux'), dict(temperature_c=25))

    def test_diode_forward_voltage_with_temperature(self):
        """An LED from 5 V through 1k: its Vf falls 2 mV/°C, so the current rises in the heat."""
        led = diode(a=1, k=2, vf=linear(2.0, -2e-3, spread=0.1, source='LED-1 datasheet fig. 7'))
        graph = Graph(
            Netlist(
                't',
                dict(R1=part('1k', {1: '5V', 2: 'A'}), D1=part('LED', {1: 'A', 2: 'GND'})),
                rails={'5V': 'supply', 'GND': 'ground'},
                devices=dict(R1=resistor(), D1=led),
            )
        )
        mode = lambda celsius: dict(
            name='t',
            rails={'5V': [5.0, 0.0], 'GND': [0, 0.0]},
            ports={},
            states={},
            conditions=dict(temperature_c=celsius),
        )
        amps = {}
        for celsius in (-20, 25, 85):
            found = solve(graph, mode(celsius), ['A'])
            amps[celsius] = found['currents']['R1']
            self.assertAlmostEqual(found['nodes']['A'][0], 2.0 - 2e-3 * (celsius - 25) - 0.1, 3)
        self.assertLess(amps[-20][1], amps[85][0])
        self.assertIn(
            dict(
                ref='D1',
                property='vf',
                of='D1',
                value=[1.79, 1.89, 1.99],
                basis='linear model (LED-1 datasheet fig. 7)',
                conditions=dict(temperature_c=80),
            ),
            solve(graph, mode(80), ['A'])['limits'],
        )

    def test_light_sensor_crossings_and_points(self):
        """An LDR on J_NTC with SJ_FIX closed: TS falls below half of REGN as the light rises."""
        board = build()
        ldr = Substitute(
            resistor(
                ohms=table(
                    {1: 200e3, 10: 40e3, 100: 6e3, 1000: 1e3}, depends='light_lux', tol=0.2, source='LDR-1 fig. 2'
                ),
                evidence=FIXTURE.EV_RES,
            ),
            mpn='RES-1',
            value='LDR',
        )
        board.circuit.option('ldr', attach={'J_NTC': ldr}, closed='SJ_FIX')
        dark = reading('TS', ratio_of='REGN', night=(0.5, None), day=(None, 0.5))
        m = board.circuit.mode('light', options='ldr').rail('REGN', 5.0).rail('GND', 0)
        m.expect.crossings('night', reads=dark, vary='light_lux', span=(1, 1000), within={0.5: (30, 80)})
        m.expect.points('night', reads=dark, vary='light_lux', at={2: 'night', 500: 'day'})
        m.expect.level('TS', below=4.0)
        found = rows(board)
        crossings, points = (
            found['circuit:mode:light:crossings:night@ldr'],
            found['circuit:mode:light:points:night@ldr'],
        )
        self.assertEqual(
            (crossings['status'], points['status']), ('pass', 'pass'), crossings['reason'] + points['reason']
        )
        self.assertEqual(crossings['evidence']['options']['ldr']['figures'], '0.5 50.8 (37.4..62.1)')
        self.assertIn('Resting on J_NTC ohms: datasheet table (LDR-1 fig. 2)', crossings['reason'])
        self.assertEqual(
            found['circuit:mode:light:level:TS@ldr']['reason'],
            'Option ldr: J_NTC ohms: light_lux is not stated: state m.condition(light_lux=...).',
        )


class Options(unittest.TestCase):
    def test_rows_and_their_options(self):
        found = rows()
        self.assertEqual(
            {id: r['status'] for id, r in found.items()},
            {
                'circuit:divider:TS@as-delivered': 'pass',
                DELIVERED: 'pass',
                'circuit:option:as-delivered': 'pass',
                EXCLUSIVE: 'pass',
                'circuit:part-evidence': 'pass',
                'circuit:divider:TS@no-thermistor': 'pass',
                'circuit:mode:charge:points:fixed@no-thermistor': 'pass',
                'circuit:option:no-thermistor': 'pass',
                POINTS: 'pass',
                CROSSINGS: 'pass',
                'circuit:option:ntc-b3435': 'pass',
                'circuit:option:ntc-b3950': 'pass',
                B3950_ON_B3435: 'unverified',
                FIXED_NTC: 'unverified',
            },
        )
        self.assertEqual(
            {name: o['status'] for name, o in found[CROSSINGS]['evidence']['options'].items()},
            {'ntc-b3435': 'pass', 'ntc-b3950': 'pass', 'b3950-bridges-b3435-part': 'fail', 'fixed-with-ntc': 'fail'},
        )
        self.assertEqual(found[CROSSINGS]['evidence']['option'], 'ntc-b3435')
        self.assertTrue(found[CROSSINGS]['reason'].startswith('Option ntc-b3435: '))
        self.assertIn('Resting on J_NTC ohms: B-value estimate (B25/85)', found[CROSSINGS]['reason'])
        self.assertEqual(
            found['circuit:part-evidence']['reason'], 'No circuit check rests on unverified part data'
        )  # the same everywhere

    def test_as_delivered_reads_cold_and_blocks_charging(self):
        table = rows()[DELIVERED]['evidence']['checks'][0]['table']
        self.assertEqual(
            {(p['read'], p['margin']) for p in table}, {('cold', '+9.8 %')}
        )  # 84.1 % of REGN against cold at 74 %
        self.assertIn(
            'TS never crosses cold (73.5 % of REGN, 73..74 %) for temperature_c -40..125: it stays above it (83.83..84.39 % at -40)',
            in_option('ntc-b3435', board=_mutated(option('ntc-b3435', attach={})))[CROSSINGS]['reason'],
        )

    def test_forbidden_options_are_hazards_that_state_what_happens(self):
        found = rows()
        self.assertTrue(
            found[B3950_ON_B3435]['reason'].startswith(
                'Option b3950-bridges-b3435-part is forbidden (hot cutoff moves to 65 °C): '
                f'label it on the silkscreen. Built anyway: {POINTS} fail: At temperature_c 50'
            )
        )
        self.assertIn(
            'TS crosses hot (34.38 % of REGN, 33.9..34.85 %) at temperature_c 63..67 (nominal 64.9), outside 55..63',
            found[B3950_ON_B3435]['reason'],
        )
        self.assertIn('TS never crosses cold', found[FIXED_NTC]['reason'])
        self.assertEqual(
            found[FIXED_NTC]['evidence']['hazard']['forbidden'], 'the thermistor no longer sets the window'
        )
        requirements = {r['id']: r['cls'] for r in build().intent['requirements']}
        self.assertEqual((requirements[B3950_ON_B3435], requirements['circuit:option:ntc-b3435']), ('unknown', 'hard'))

    def test_swapped_resistor_values_fail_the_options_that_use_them(self):
        swap = lambda netlist: set_value('R_FIX', '56k')(set_value('R_BOT2', '10k')(netlist))
        flips(
            self,
            build,
            swap,
            'circuit:divider:TS@no-thermistor',
            to='fail',
            says=('Option no-thermistor:', 'TS is at 0.7813 of REGN'),
            also=('circuit:mode:charge:points:fixed@no-thermistor', POINTS, CROSSINGS, B3950_ON_B3435, FIXED_NTC),
        )
        flips(
            self,
            build,
            swap,
            CROSSINGS,
            to='fail',
            says=('Option ntc-b3950:', 'TS never crosses cold'),
            also=(
                'circuit:divider:TS@no-thermistor',
                'circuit:mode:charge:points:fixed@no-thermistor',
                POINTS,
                B3950_ON_B3435,
                FIXED_NTC,
            ),
        )

    def test_a_wrong_jumper_fails_the_points_and_the_exclusion(self):
        flips(
            self,
            build,
            option('ntc-b3950', closed=('SJ_A', 'SJ_FIX')),
            POINTS,
            to='fail',
            says=('Option ntc-b3950: At temperature_c -8 TS reads normal',),
            also=(EXCLUSIVE, CROSSINGS, 'circuit:option:ntc-b3950'),
        )
        flips(
            self,
            build,
            option('ntc-b3950', closed=('SJ_A', 'SJ_FIX')),
            EXCLUSIVE,
            to='fail',
            says=('Option ntc-b3950 has SJ_FIX and J_NTC, which exclude each other', 'declare it forbidden='),
            also=(POINTS, CROSSINGS, 'circuit:option:ntc-b3950'),
        )

    def test_the_b3950_bridges_with_the_b3435_part_cut_off_at_65(self):
        flips(
            self,
            build,
            option('ntc-b3950', attach={'J_NTC': FIXTURE.NTC_B3435}),
            CROSSINGS,
            to='fail',
            says=(
                'Option ntc-b3950:',
                'TS crosses hot (34.38 % of REGN, 33.9..34.85 %) at temperature_c 63..67 (nominal 64.9), outside 55..63',
            ),
            also=(POINTS, 'circuit:option:ntc-b3950'),
        )

    def test_a_missing_attachment_fails(self):
        flips(
            self,
            build,
            option('ntc-b3435', attach={}),
            POINTS,
            to='fail',
            says=('Option ntc-b3435: At temperature_c 5 TS reads cold',),
            also=(CROSSINGS, 'circuit:option:ntc-b3435'),
        )

    def test_the_option_row_checks_its_jumpers_and_lands(self):
        found = in_option(
            'ntc-b3950', board=_mutated(option('ntc-b3950', closed=('SJ_A', 'R_FIX'), attach={'U1': FIXTURE.NTC_B3950}))
        )
        self.assertEqual(found['circuit:option:ntc-b3950']['status'], 'fail')
        self.assertIn(
            'R_FIX is modelled as resistor; the contract needs jumper', found['circuit:option:ntc-b3950']['reason']
        )
        self.assertIn(
            'U1 is fitted with a ic: attach= puts a part on an empty land', found['circuit:option:ntc-b3950']['reason']
        )

    def test_declarations(self):
        board = build()
        with self.assertRaisesRegex(DesignError, 'both closed and open'):
            board.circuit.option('odd', closed='SJ_A', open='SJ_A')
        with self.assertRaisesRegex(DesignError, 'takes a reason only'):
            _bare().circuit.option('as-delivered', closed='SJ_A')
        with self.assertRaisesRegex(DesignError, 'unknown part'):
            board.circuit.option('typo', closed='SJ_Q')
        with self.assertRaisesRegex(DesignError, 'bands expected must be among'):
            board.circuit.mode('x').expect.points(
                'p', reads=reading('TS', of='U1.ts', cold=('cold', None)), vary='temperature_c', at={0: 'hot'}
            )
        board.expect.pull('U1.ts', to=board.nets['GND'], options='ntc-typo')
        stray = rows(board)['circuit:pull:U1.ts@ntc-typo']
        self.assertEqual(
            (stray['status'], stray['reason']),
            (
                'fail',
                'circuit:pull:U1.ts@ntc-typo is asked in options ntc-typo, which are not '
                'declared: declare them with board.circuit.option(...).',
            ),
        )

    def test_a_mode_states_its_conditions(self):
        board = build()
        board.circuit.mode('warm', options='ntc-b3435').rail('REGN', 5.0).rail('GND', 0).condition(
            temperature_c=45
        ).expect.level('TS', below=2.0)
        found = rows(board)['circuit:mode:warm:level:TS@ntc-b3435']
        self.assertEqual(found['reason'], 'Option ntc-b3435: TS is 2.264 V at worst, not below 2 V.')
        self.assertEqual(found['evidence']['conditions']['conditions'], dict(temperature_c=45))


class Composition(unittest.TestCase):
    def test_options_in_each_population_variant(self):
        board = build(lite=True)  # lite leaves R_BOT2 off: the B3950 divider loses its bottom leg
        found = rows(board)[CROSSINGS]
        self.assertEqual(
            (found['status'], found['evidence']['variant'], found['evidence']['option']), ('fail', 'lite', 'ntc-b3950')
        )
        self.assertTrue(found['reason'].startswith('Option ntc-b3950: '), found['reason'])
        self.assertEqual(rows(board, variant='full')[CROSSINGS]['status'], 'pass')
        board = build(lite=True)
        board.circuit.option('lite-only', variant='lite', reason='only the lite assembly')
        board.circuit.option('elsewhere', variant='none')
        found = rows(board, variant='full')
        self.assertNotIn('circuit:option:lite-only', found)
        self.assertEqual(rows(board, variant='lite')['circuit:option:lite-only']['status'], 'pass')
        self.assertIn(
            'names variant none, which the board does not have (full, lite)',
            found['circuit:option:elsewhere']['reason'],
        )

    def test_substitution_in_every_option(self):
        twelve = Substitute(
            resistor(ohms=12e3, tol=0.01, evidence=FIXTURE.EV_RES), mpn='RES-1', footprint='Interop:Quad'
        )
        data = report.collect(build(), substitute={'R_FIX': twelve})
        changed = {c['id']: (c['before']['status'], c['after']['status']) for c in data['substitution']['changes']}
        self.assertEqual(changed['circuit:divider:TS@no-thermistor'], ('pass', 'fail'))
        self.assertEqual(changed['circuit:substitute:R_FIX'], ('absent', 'pass'))
        self.assertNotIn(CROSSINGS, changed)

    def test_report_tables(self):
        data = report.collect(build())
        table = {row['option']: row for row in data['options']['circuit_option_fixture']}
        self.assertEqual(
            list(table),
            ['as-delivered', 'no-thermistor', 'ntc-b3435', 'ntc-b3950', 'b3950-bridges-b3435-part', 'fixed-with-ntc'],
        )
        self.assertEqual(table['ntc-b3950']['configuration'], 'SJ_A, SJ_B closed; NTC-3950 at J_NTC')
        self.assertEqual(
            (table['fixed-with-ntc']['forbidden'], table['fixed-with-ntc']['status']),
            ('the thermistor no longer sets the window', 'fail'),
        )
        matrix = {row['row']: row for row in data['option rows']['circuit_option_fixture']}
        self.assertEqual(
            matrix[f'`{CROSSINGS}`']['b3950-bridges-b3435-part (forbidden)'],
            'fail (cold -3.8 (-7..-0.9); warm 48.6 (46.9..50.4); hot 64.9 (63..67))',
        )
        self.assertEqual(matrix[f'`{CROSSINGS}`']['as-delivered'], '-')
        points = {row['at']: row for row in data['points']['circuit_option_fixture']}
        self.assertEqual(
            points['temperature_c 50'],
            {
                'at': 'temperature_c 50',
                'as-delivered': 'cold +9.8 %',
                'no-thermistor': 'normal +13.1 %',
                'ntc-b3435': 'warm +2.5 %',
                'ntc-b3950': 'warm +2.4 %',
                'b3950-bridges-b3435-part (forbidden)': 'warm -0.3 % FAIL',
                'fixed-with-ntc (forbidden)': 'hot -1.4 % FAIL, expected warm',
            },
        )
        self.assertIn('## points\n', report.markdown(data))
        self.assertEqual(data['summary']['blocking'], [])

    def test_sweep_reports_every_combination(self):
        found = sweep(
            build(),
            ('SJ_A', 'SJ_B', 'SJ_FIX'),
            attach={'J_NTC': {'none': None, 'B3435': FIXTURE.NTC_B3435, 'B3950': FIXTURE.NTC_B3950}},
            rows=(CROSSINGS,),
        )
        self.assertEqual(len(found), 24)
        by = {row['combination']: row for row in found}
        self.assertEqual(by['SJ_A, SJ_B closed; J_NTC: B3950']['declared'], 'ntc-b3950')
        self.assertEqual(by['no jumper closed; J_NTC: none']['declared'], 'as-delivered')
        self.assertEqual(by['SJ_FIX closed; J_NTC: B3435']['forbidden'], 'the thermistor no longer sets the window')
        self.assertEqual(by['SJ_FIX closed; J_NTC: B3950']['forbidden'], 'exclusive SJ_FIX / J_NTC')
        undeclared = by['SJ_A closed; J_NTC: B3950']
        self.assertEqual((undeclared['declared'], undeclared['status']), ('', 'fail'))
        self.assertIn('fail (cold 8.9 (7.1..10.7); warm 47.2 (45.8..48.7); hot 60.4 (58.8..62.1))', undeclared['rows'])
        with self.assertRaisesRegex(DesignError, 'more than limit=16'):
            sweep(
                build(),
                ('SJ_A', 'SJ_B', 'SJ_FIX'),
                attach={'J_NTC': {'none': None, 'B3435': FIXTURE.NTC_B3435, 'B3950': FIXTURE.NTC_B3950}},
                limit=16,
            )

    def test_compiled_design_keeps_the_options(self):
        with mock.patch.dict(
            os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}
        ):
            data = compile_design('circuit_option_fixture', project=PROJECT.root)[0]
        intent = json.loads(data['intent_json'])
        self.assertEqual(
            [item['name'] for item in intent['circuit_options'] if 'name' in item][:2],
            ['as-delivered', 'no-thermistor'],
        )
        source, compiled = rows(), {row['id']: row for row in circuit.findings(data)}
        self.assertEqual({id: r['status'] for id, r in compiled.items()}, {id: r['status'] for id, r in source.items()})
        self.assertEqual(compiled[CROSSINGS]['evidence']['options'], source[CROSSINGS]['evidence']['options'])

    def test_a_system_instance_in_an_option_and_system_options(self):
        unit = System('unit')
        main = unit.board('main', build(), option='ntc-b3950')
        unit.mode('cold').rail(main.net('REGN'), 5.0).rail(main.net('GND'), 0).condition(temperature_c=5).expect.level(
            main.net('TS'), below=3.65
        )
        self.assertEqual(
            {r['id']: r['status'] for r in unit.findings()}, {'system:unit:mode:cold:level:main/TS': 'pass'}
        )
        with self.assertRaisesRegex(DesignError, 'has no build option ntc-x'):
            unit.board('other', build(), option='ntc-x')
        unit = System('unit')
        main = unit.board('main', build())
        unit.option('bridged', closed=main['SJ_FIX'])
        unit.mode('on').rail(main.net('REGN'), 5.0).rail(main.net('GND'), 0).expect.level(
            main.net('TS'), below=3.5, options='bridged'
        )
        found = {r['id']: r for r in unit.findings()}
        self.assertEqual(
            {id: r['status'] for id, r in found.items()},
            {'system:unit:option:bridged': 'pass', 'system:unit:mode:on:level:main/TS@bridged': 'pass'},
        )
        self.assertEqual(
            found['system:unit:mode:on:level:main/TS@bridged']['reason'], 'Option bridged: main/TS is 2.919..2.968 V'
        )


def _bare():
    with mock.patch.object(FIXTURE, 'options', lambda board: board):
        return build()


def _mutated(mutation):
    """The board with an option changed in its declarations, for rows evaluate() gives in that option directly."""
    board = build()
    netlist = mutation(board.circuit.netlist())
    for item in board.intent['circuit_options']:
        if item.get('name') in netlist.options:
            item.update(netlist.options[item['name']])
    return board


if __name__ == '__main__':
    unittest.main()
