# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Edge times in modes, supply pads without a net as mode rails, and what-if part substitution (pcbdc/circuit: modes,
solve, graph.load, whatif; docs/circuit/internals.md 7, 9) on the timing fixture, against hand-computed RC figures."""

import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import DesignError
from pcbdc.circuit import Evidence, nmos, pmos, report
from pcbdc.circuit.__main__ import main
from pcbdc.circuit.contracts import BASELINE
from pcbdc.circuit.options import Substitute, compare, substitute
from pcbdc.circuit.system import System
from pcbdc.circuit.testing import flips, model, remove, set_value
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_timing_fixture')
build, PARTS = FIXTURE.build, FIXTURE.PARTS
RISE, SETTLES, LIT = (
    'circuit:mode:bus-idle:rise:SDA_HV',
    'circuit:mode:load-off:settles:EN_N',
    'circuit:mode:module-on:level:LED_DRV',
)
SHIFTER, FIT = 'circuit:level-shifter:Q1', 'circuit:substitute:Q2'
RISE_S = 4.7e3 * (100 + 10 + 10) * 1e-12 * math.log(5 / (5 - 3.5))  # R2 times cable, U2.in and Q1 drain
START = 5 * 100 / (10e3 + 100)  # U1.en low: vol 0.4 V at 4 mA is 100 ohm against R3
SETTLES_S = 10e3 * (500 + 5) * 1e-12 * math.log((5 - START) / (5 - 4.4))  # R3 times Q2 ciss and U1.en


def rows(board=None, **options):
    return {row['id']: row for row in circuit.findings(board or build(), **options)}


def pfet(**props):
    return pmos(
        g=1,
        s=2,
        d=3,
        **{
            **dict(
                vgs_th=(0.6, 1.2),
                vgs_on=2.5,
                rds_on=0.1,
                body_vf=(0.5, 1.2),
                coss=100e-12,
                evidence=FIXTURE.EV['PFET-1'],
            ),
            **props,
        },
    )


class Timing(unittest.TestCase):
    def test_edges_against_hand_computed_rc(self):
        found = rows()
        self.assertEqual(
            {key: found[key]['status'] for key in (SHIFTER, RISE, SETTLES, LIT, BASELINE)},
            dict.fromkeys((SHIFTER, RISE, SETTLES, LIT, BASELINE), 'pass'),
        )
        rise, load = found[RISE]['evidence']['checks'][0], found[RISE]['evidence']['checks'][-1]
        self.assertAlmostEqual(rise['seconds'] / RISE_S, 1, 5)
        self.assertEqual(
            (rise['ohms'], rise['farads'], rise['start'], rise['threshold'], rise['value']),
            (4700.0, 1.2e-10, 0.0, 3.5, '679 ns'),
        )
        self.assertEqual(
            (load['what'], load['values'], load['stated']), ('load', {'Q1 drain': 1e-11, 'U2.in': 1e-11}, 1e-10)
        )
        self.assertIn('first-order RC estimate', found[RISE]['reason'])
        self.assertIn('no Miller plateau unless qg is given, no transmission-line effects', found[RISE]['reason'])
        settles = found[SETTLES]['evidence']['checks'][0]
        self.assertAlmostEqual(settles['seconds'] / SETTLES_S, 1, 5)
        self.assertAlmostEqual(settles['start'], START, 9)  # where EN_N stands in load-on
        self.assertEqual(
            (settles['ohms'], settles['farads'], found[SETTLES]['evidence']['expected']['after']['name']),
            (10000.0, 5.05e-10, 'load-on'),
        )
        self.assertEqual(found[SETTLES]['reason'][:46], 'EN_N rises above 4.4 V in 10.66 us at worst, w')

    def test_a_larger_pull_up_or_gate_capacitance_fails_the_edge(self):
        flips(
            self,
            build,
            set_value('R2', '22k'),
            RISE,
            to='fail',
            says=(
                'SDA_HV rises from 0 V above VIH 3.5 V of U2.in in 3.178 us at worst (R_th 22 kohm times 120 pF',
                'more than 1 us',
            ),
        )
        flips(
            self,
            build,
            model('Q2', pfet(ciss=2e-9)),
            SETTLES,
            to='fail',
            says=('in 42.31 us at worst', 'times 2.005 nF', 'more than 20 us'),
        )
        flips(
            self, build, model('Q2', pfet(qg=(9e-9, 4.5))), SETTLES, to='fail', says=('times 2.005 nF',)
        )  # 9 nC at 4.5 V: Miller included
        flips(self, build, remove('R3'), SETTLES, to='fail', says=('EN_N floats',))

    def test_a_missing_capacitance_names_the_property(self):
        flips(
            self,
            build,
            model('Q2', pfet()),
            SETTLES,
            to='unverified',
            also=(BASELINE,),
            says=('Q2 gate: ciss is not stated: state ciss= or qg=(coulombs, at volts) in its device model',),
        )
        receiver = circuit.ic(
            dict(
                vdd=circuit.port(1, 'supply'),
                gnd=circuit.port(2, 'ground'),
                **{'in': circuit.port(3, 'input', supply='vdd', vih='0.7*vdd', leak_ua=0)},
            ),
            evidence=FIXTURE.EV['RX-5'],
        )
        flips(
            self,
            build,
            model('U2', receiver),
            RISE,
            to='unverified',
            also=(BASELINE,),
            says=('U2.in: c_in is not stated: state c_in= in port(...) of the device model of U2',),
        )

    def test_a_level_beyond_the_settled_one_is_never_reached(self):
        board = build()
        m = (
            board.circuit.mode('high', reason='')
            .rail('3V3', 3.3)
            .rail('5V', 5.0)
            .rail('GND', 0)
            .release('U1.sda')
            .release('U1.en')
        )
        m.expect.rise('SDA_HV', within_s=1e-6, to=5.5)
        self.assertEqual(
            rows(board)['circuit:mode:high:rise:SDA_HV']['reason'][:56],
            'SDA_HV settles at 5 V in mode high, never above 5.5 V.',
        )
        for wrong in (
            lambda: m.expect.rise('SDA_HV', within_s=1e-6, to='vih'),
            lambda: m.expect.settles('SDA_HV', within_s=1e-6, to=2, after='load-on'),
            lambda: m.expect.fall('SDA_HV', within_s=0, to=1),
        ):
            self.assertRaises(DesignError, wrong)


class ModuleSupply(unittest.TestCase):
    def test_a_supply_pad_without_a_net_is_a_rail_of_the_mode(self):
        board = build()
        item = next(item for item in board.intent['circuit_modes'] if item['id'] == LIT)
        self.assertEqual(
            (item['mode']['rails'], 'U3.vout' in board.circuit.rails),
            ({'GND': [0, 0.0], 'U3.vout': [3.3, 0.05]}, False),
        )
        level = rows(board)[LIT]['evidence']['checks'][0]
        self.assertEqual(
            (level['solved']['volts']['U3.1'], level['solved']['volts']['LED_DRV']),
            ([3.135, 3.465], [3.10396, 3.430693]),
        )
        bare = build()
        m = bare.circuit.mode('bare', reason='').rail('GND', 0).drive('U3.out', 'high')
        m.expect.level('LED_DRV', above=2.5)
        self.assertEqual(
            rows(bare)['circuit:mode:bare:level:LED_DRV']['reason'],
            "U3.out: driving high needs the voltage of its supply port, which is on U3.1: state m.rail('U3.1', volts).",
        )
        m.rail('U3.1', 3.3)  # the pad by number does as well
        self.assertEqual(rows(bare)['circuit:mode:bare:level:LED_DRV']['status'], 'pass')
        self.assertRaises(DesignError, lambda: m.rail('U9.1', 3.3))

    def test_in_a_system(self):
        unit = System('unit')
        unit.board('a', build())
        m = unit.mode('module-on').rail('a/GND', 0).rail('a/U3.vout', 3.3).drive('a/U3.out', 'high')
        m.expect.level('a/LED_DRV', above=2.5)
        self.assertEqual(
            {row['id']: row['status'] for row in unit.findings()},
            {'system:unit:mode:module-on:level:a/LED_DRV': 'pass'},
        )


class Substitution(unittest.TestCase):
    def test_pinout_footprint_and_pads(self):
        exchanged = nmos(
            g=1,
            s=3,
            d=2,
            vgs_th=(0.8, 1.5),
            vgs_on=2.5,
            rds_on=3.0,
            ciss=50e-12,
            coss=10e-12,
            evidence=Evidence('Other', 'NFET-X', 'SOT-23', lcsc=('C9',), **FIXTURE.REVIEWED),
        )
        found = rows(substitute={'Q1': Substitute(exchanged, footprint='Interop:Bus3')})
        self.assertEqual(
            (
                found[SHIFTER]['status'],
                found['circuit:substitute:Q1']['status'],
                found['circuit:substitute:Q1']['reason'],
            ),
            ('fail', 'pass', 'Q1: NFET-X (C9) in place of NFET-3. Same footprint Interop:Bus3.'),
        )
        self.assertIn('source (pad 3) is on SDA_HV, expected SDA_LV', found[SHIFTER]['reason'])
        self.assertEqual(
            found[SHIFTER]['evidence']['devices']['Q1']['fitted'],
            dict(manufacturer='Other', mpn='NFET-X', lcsc='C9', origin='substitute'),
        )
        self.assertEqual(
            rows(substitute={'Q1': Substitute(exchanged, footprint='Interop:Quad')})['circuit:substitute:Q1']['reason'],
            'Q1: NFET-X (C9) needs the footprint Interop:Quad, the board has Interop:Bus3: it does not fit the land pattern.',
        )
        self.assertEqual(
            rows(substitute={'Q1': exchanged})['circuit:substitute:Q1']['reason'],
            'Q1: NFET-X (C9) states no footprint (package SOT-23) to compare with the land pattern Interop:Bus3: state it with '
            'Substitute(..., footprint=...).',
        )
        wide = nmos(g=1, s=2, d=4, evidence=FIXTURE.EV['NFET-3'])
        self.assertIn(
            'Q1: NFET-3 (C102) has pad 4 that the land pattern of Q1 lacks (1, 2, 3)',
            rows(substitute={'circuit_timing_fixture/Q1': wide})['circuit:substitute:Q1']['reason'],
        )
        self.assertRaises(DesignError, lambda: rows(substitute={'Q9': exchanged}))

    def test_a_larger_gate_capacitance_fails_the_turn_off(self):
        flips(
            self,
            build,
            substitute({'Q2': PARTS['PFET-9']}),
            SETTLES,
            to='fail',
            also=(FIT,),
            says=('in 42.31 us at worst', 'more than 20 us'),
        )
        self.assertEqual(
            rows(substitute={'Q2': PARTS['PFET-1']})[FIT]['reason'],
            'Q2: PFET-1 (C103) in place of PFET-1. Same footprint Interop:Bus3.',
        )

    def test_the_report_leads_with_what_changes(self):
        data = report.collect(build(), substitute={'Q2': PARTS['PFET-9']})
        changes = data['substitution']['changes']
        self.assertEqual(
            [(c['id'], c['before']['status'], c['after']['status']) for c in changes],
            [(SETTLES, 'pass', 'fail'), (FIT, 'absent', 'pass')],
        )
        self.assertEqual(
            (changes[0]['before']['figures'][:8], changes[0]['after']['figures'][:8], data['substitution']['compared']),
            ('10.66 us', '42.31 us', 5),
        )
        self.assertEqual(
            data['substitution']['parts']['Q2'],
            dict(
                name='PFET-9 (C104)',
                manufacturer='Maker',
                mpn='PFET-9',
                lcsc='C104',
                footprint='Interop:Bus3',
                package='fixture',
                kind='pmos',
                pads=['1', '2', '3'],
            ),
        )
        self.assertEqual(data['summary']['blocking'], [SETTLES])
        text = report.markdown(data)
        self.assertLess(text.index('## Substitution'), text.index('## Wiring'))
        self.assertIn('| `Q2` | PFET-9 (C104) | Interop:Bus3 | pmos |', text)
        self.assertIn(
            f'| `{SETTLES}` | pass (10.66 us; farads 5.05e-10) | **fail (42.31 us; farads 2.005e-09)** |', text
        )
        self.assertEqual(compare(circuit.findings(build()), circuit.findings(build())), [])

    def test_command(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {'PCBDC_PROJECT': str(PROJECT.root)}),
            mock.patch('builtins.print'),
        ):
            self.assertEqual(
                main(
                    [
                        'circuit_timing_fixture',
                        '--parts',
                        'circuit_timing_fixture:PARTS',
                        '--substitute',
                        'Q2=PFET-9',
                        '-o',
                        tmp,
                    ]
                ),
                1,
            )
            written = json.loads((Path(tmp) / 'circuit_timing_fixture-circuit.json').read_text())
            self.assertEqual([c['id'] for c in written['substitution']['changes']], [SETTLES, FIT])
            self.assertEqual(
                main(
                    [
                        'circuit_timing_fixture',
                        '--parts',
                        'circuit_timing_fixture',
                        '--substitute',
                        'Q2=NFET',
                        '-o',
                        tmp,
                    ]
                ),
                0,
            )  # attribute NFET
            self.assertEqual(
                json.loads((Path(tmp) / 'circuit_timing_fixture-circuit.json').read_text())['substitution']['parts'][
                    'Q2'
                ]['kind'],
                'nmos',
            )
            self.assertRaises(
                DesignError,
                lambda: main(
                    ['circuit_timing_fixture', '--parts', 'circuit_timing_fixture:PARTS', '--substitute', 'Q2=NOPE']
                ),
            )
            with self.assertRaises(SystemExit), mock.patch('sys.stderr'):
                main(['circuit_timing_fixture', '--substitute', 'Q2=PFET-9'])

    def test_in_a_system(self):
        def unit():
            system = System('unit')
            system.board('a', build())
            on = system.mode('on').rail('a/5V', 5.0).rail('a/3V3', 3.3).rail('a/GND', 0).drive('a/U1.en', 'low')
            off = system.mode('off').rail('a/5V', 5.0).rail('a/3V3', 3.3).rail('a/GND', 0).release('a/U1.en')
            off.expect.settles('a/EN_N', within_s=20e-6, to=4.4, after=on)
            return system

        flips(
            self,
            unit,
            substitute({'a/Q2': PARTS['PFET-9']}),
            'system:unit:mode:off:settles:a/EN_N',
            to='fail',
            also=('system:unit:substitute:a/Q2',),
            says=('in 42.31 us at worst',),
        )
        data = report.collect([unit()], substitute={'Q2': PARTS['PFET-9']})
        self.assertEqual(
            [c['id'] for c in data['substitution']['changes']],
            ['system:unit:mode:off:settles:a/EN_N', 'system:unit:substitute:a/Q2'],
        )


if __name__ == '__main__':
    unittest.main()
