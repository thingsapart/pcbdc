# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Datasheet needs on their fixture (pcbdc/circuit/support.py; docs/circuit/datasheets.md): declared with the part,
providers found in the wiring, exclusive providers matched over the board, shared pull-ups, conditions, and the
compile-time pairing that becomes pin proximities."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import DesignError, Hard, Soft
from pcbdc.circuit import Device, bypass, ic, port, pull, series
from pcbdc.circuit.testing import flips, remove, rewire, set_value
from pcbdc.compiler import compile_design
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_support_fixture')
VDD, SDA, CIN, LX, COUT, SENSOR_SDA = (
    f'circuit:support:{need}' for need in ('U1:vdd', 'U1:sda', 'U2:cin', 'U2:lx', 'U2:cout', 'U3:sda')
)
MODELS = {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}


def rows(board):
    return {row['id']: row for row in circuit.findings(board) if row['id'].startswith('circuit:support:')}


class Declared(unittest.TestCase):
    def test_a_part_with_needs_brings_one_requirement_per_need(self):
        board = FIXTURE.build()
        found = {r['id']: r['cls'] for r in board.intent['requirements'] if r['id'].startswith('circuit:support:')}
        self.assertEqual(found, {VDD: Hard, SDA: Hard, CIN: Hard, LX: Hard, COUT: Hard, SENSOR_SDA: Hard})
        item = next(i for i in board.intent['circuit_support'] if i['id'] == VDD)
        self.assertEqual((item['pins'], item['to']), (['U1.1', 'U1.2'], 'U1.3'))  # role vdd resolved to its pads

    def test_should_is_soft_and_a_need_names_a_role_or_a_pad(self):
        need = bypass('9', to='gnd', farads=(1e-7, None), level='should', source='s')
        device = FIXTURE.MCU.device.needing(need)
        board = FIXTURE.build()
        with self.assertRaisesRegex(DesignError, 'neither a role'):
            board.device('U1', device)
        board.device(
            'U1',
            FIXTURE.MCU.device.needing(
                bypass('2', to='gnd', farads=(1e-7, None), level='should', name='extra', source='s')
            ),
        )
        self.assertEqual(
            next(r['cls'] for r in board.intent['requirements'] if r['id'] == 'circuit:support:U1:extra'), Soft
        )

    def test_a_model_without_needs_does_not_switch_the_obligations_off(self):
        board = FIXTURE.build()
        board.device('U1', ic(dict(vdd=port((1, 2), 'supply'), gnd=port(3, 'ground')), evidence=FIXTURE.ev('MCU-1')))
        self.assertIn(VDD, rows(board))

    def test_needs_round_trip_and_names_are_unique(self):
        device = FIXTURE.BUCK.device
        self.assertEqual(Device.from_dict(json.loads(json.dumps(device.to_dict()))), device)
        self.assertNotIn(
            'needs', ic(dict(vdd=port(1, 'supply'))).to_dict()
        )  # a model without needs serialises as before
        with self.assertRaisesRegex(DesignError, 'share a name'):
            device.needing(pull('fb', to='gnd', ohms=(1, None), name='cin', source='s'))
        with self.assertRaisesRegex(DesignError, 'source'):
            series('lx', 'fb', kind='link', source='')


class Rows(unittest.TestCase):
    def test_the_fixture_passes(self):
        found = rows(FIXTURE.build())
        self.assertEqual({k: r['status'] for k, r in found.items()}, dict.fromkeys(found, 'pass'))
        self.assertIn('C4 (4.7 uF)', found[COUT]['reason'])

    def test_a_missing_or_wrong_capacitor_fails(self):
        flips(self, FIXTURE.build, remove('C4'), COUT, to='fail', says=('no capacitor of its own', 'U2.3 (FB)'))
        flips(self, FIXTURE.build, set_value('C1', '10nF'), VDD, to='fail', says=('C1 is 10 nF, needs 80 nF',))

    def test_an_exclusive_provider_serves_one_need(self):
        # two VDD pins and the regulator input share 3V3: three capacitors are needed, and the pin that is short fails
        flips(self, FIXTURE.build, remove('C2'), VDD, to='fail', says=('of its own', 'C3 serves another need'))

    def test_a_need_that_may_share_takes_any_capacitor_there(self):
        mcu = FIXTURE.MCU.device
        shared = Device(mcu.kind, mcu.roles, mcu.props, mcu.evidence).needing(
            bypass('vdd', to='gnd', farads=(80e-9, None), own=False, name='vdd', source='s')
        )
        board = FIXTURE.build(omit=('C2',))
        board.device('U1', shared)
        self.assertEqual(rows(board)[VDD]['status'], 'pass')
        self.assertEqual(rows(board)[CIN]['status'], 'pass')  # C3 still serves the regulator alone

    def test_the_net_tie_joins_feedback_and_output(self):
        flips(self, FIXTURE.build, remove('NT1'), COUT, to='fail', also=(LX,))

    def test_a_shared_pull_up_is_judged_for_every_device_on_the_bus(self):
        flips(self, FIXTURE.build, set_value('R1', '680'), SDA, to='fail', says=('680 ohm',), also=(SENSOR_SDA,))

    def test_an_inductor_left_out_fails_and_its_properties_are_checked(self):
        flips(self, FIXTURE.build, remove('L1'), LX, to='fail', says=('no link of its own',))
        weak = FIXTURE.INDUCTOR.__class__(
            'link', FIXTURE.INDUCTOR.roles, dict(FIXTURE.INDUCTOR.props, i_max=1.0), FIXTURE.INDUCTOR.evidence
        )
        board = FIXTURE.build()
        board.device('L1', weak)
        self.assertIn('L1 i_max is 1 A, needs 1.5 A or more', rows(board)[LX]['reason'])

    def test_a_need_does_not_apply_in_the_mode_its_condition_excludes(self):
        found = {
            r['id']: r
            for r in circuit.evaluate(
                rewire('U2.3', 'GND')(circuit.netlists(FIXTURE.build())[0]), FIXTURE.build().intent
            )
        }
        self.assertEqual((found[LX]['status'], found[COUT]['status']), ('pass', 'pass'))
        self.assertIn('does not apply: U2.3 is on GND', found[LX]['reason'])


class Layout(unittest.TestCase):
    def compiled(self, **args):
        with mock.patch.dict(os.environ, MODELS):
            return compile_design('circuit_support_fixture', args, project=PROJECT.root)[0]

    def test_bound_pairs_become_pin_proximities_nearest_first(self):
        data = self.compiled()
        intent = json.loads(data['intent_json'])
        self.assertEqual(
            {r['id']: r['check'] for r in intent['requirements'] if '@' in r['id']},
            dict.fromkeys((VDD + '@1', VDD + '@2', LX + '@2', COUT + '@3'), 'pin-proximity'),
        )
        self.assertEqual(
            next(i['bound'] for i in intent['circuit_support'] if i['id'] == VDD), {'U1.1': 'C2', 'U1.2': 'C1'}
        )
        pairs = {item['id']: (item['a'], item['b']) for item in intent['pin_proximity']}
        self.assertEqual(pairs[VDD + '@1'], ('U1.1', 'C2.1'))
        self.assertEqual(pairs[LX + '@2'], ('U2.2', 'L1.1'))
        self.assertEqual(pairs[COUT + '@3'], ('L1.2', 'C4.1'))  # beside='lx': from the inductor's pad on the same node
        found = {row['id']: row for row in circuit.findings(data)}
        self.assertIn('U1.1: C2', found[VDD]['reason'])  # the netlist row names the provider the layout binds
        # needs without path_mm or loop_nh declare no routed-path rows and store no limits (tests/test_routed_paths.py)
        self.assertFalse([r for r in intent['requirements'] if r['check'] == 'routed-path'])
        self.assertFalse([i for i in intent['circuit_support'] if {'path_mm', 'loop_nh', 'returns'} & set(i)])


if __name__ == '__main__':
    unittest.main()
