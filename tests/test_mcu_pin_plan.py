# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MCU pin planner (pin_plan.plan): a net shared by two MCU modules."""

import json
import unittest
from unittest import mock

from pcbdc import pin_plan


class Table:
    """Pads 1..4 are GPIO 0..3; every GPIO can carry every function."""

    HEADER_GPIO = {'1': 0, '2': 1, '3': 2, '4': 3}

    def allows(self, gpio, kind, instance=None, role=None):
        return True

    def pwm_output(self, gpio):
        return gpio


class FakeProject:
    def module(self, name):
        return Table()


def design():
    # U_A pads at x=0..3 (y=0); U_B pads at x=0..3 (y=10). Net SHARED joins
    # U_A pad 1 (x=0), U_B pad 4 (x=3) and R2 below U_A at x=0, so U_A keeps
    # SHARED at x=0 and U_B must move SHARED toward U_A (x=0).
    nets = ['SHARED', 'LOCAL_A']
    components = [
        dict(reference='U_A', first_pad=0, pad_count=4),
        dict(reference='U_B', first_pad=4, pad_count=4),
        dict(reference='R1', first_pad=8, pad_count=1),
        dict(reference='R2', first_pad=9, pad_count=1),
    ]
    pads, xy = [], []
    for c, (ref, y) in enumerate((('U_A', 0.0), ('U_B', 10.0))):
        for k in range(4):
            pads.append(dict(number=str(k + 1), component=c, net=-1))
            xy.append((float(k), y))
    pads.append(dict(number='1', component=2, net=1))
    xy.append((0.0, -5.0))
    pads.append(dict(number='1', component=3, net=0))
    xy.append((0.0, -5.0))
    pads[0]['net'] = 0  # U_A.1 = SHARED
    pads[1]['net'] = 1  # U_A.2 = LOCAL_A
    pads[7]['net'] = 0  # U_B.4 = SHARED
    signals = {'SHARED': ['gpio', None, None], 'LOCAL_A': ['gpio', None, None]}
    intent = dict(
        permissions=dict(pin_swaps=True),
        placement_guidance=dict(
            mcu_pin_functions={'U_A': dict(table='t', signals=signals), 'U_B': dict(table='t', signals=signals)}
        ),
    )
    data = dict(
        intent_json=json.dumps(intent),
        nets=[dict(name=n) for n in nets],
        components=components,
        pads=pads,
        relationships=[],
    )
    return data, xy


class SharedNetTest(unittest.TestCase):
    def test_second_module_moves_shared_net_toward_first(self):
        data, xy = design()
        with mock.patch('pcbdc.project.Project.open', return_value=FakeProject()):
            moves, report = pin_plan.plan(data, xy)
        by_group = {r['group']: r for r in report}
        u_b = by_group['mcu:U_B']
        self.assertEqual([(r['net'], r['was_gpio'], r['gpio']) for r in u_b['moved']], [('SHARED', 3, 0)])
        self.assertLess(u_b['cost_mm_after'], u_b['cost_mm_before'])
        # SHARED now sits on U_B.1 (pad index 4), directly above U_A's SHARED pin.
        self.assertEqual(data['pads'][moves[4]]['net'], 0)


if __name__ == '__main__':
    unittest.main()
