# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Verification of usbc_breadboard_power: the board's checks give the recorded result, the numbers behind its
decisions hold, and each check of a protective function fails when that function is broken.

    python3 -m unittest test_board        # in this directory, with pcbdc importable and KiCad's footprints found

A declaration that no mistake can flip checks nothing, so each contract is tested by a mutation of the netlist
(pcbdc.circuit.testing): a part on the wrong net, a wrong value, exchanged pads, a switch that no longer blocks.

Parts
  1. The recorded result
  2. Design arithmetic (regulator headroom and heat, current limit)
  3. Mutations: break each protection once
"""

from dataclasses import replace
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'boards'))

from pcbdc.annotations import findings  # noqa: E402
from unittest import mock  # noqa: E402

from pcbdc import Board  # noqa: E402
from pcbdc.circuit.testing import flips, model, rewire, set_value, swap_pads  # noqa: E402
from pcbdc.project import Project  # noqa: E402

import usbc_breadboard_power as bp  # noqa: E402

PROJECT = Project.open(HERE)


def build():
    with PROJECT.activate():
        return bp.build()


# ---- Part 1: the recorded result ----

OPEN_ROWS = {  # README "Verification": what only a person or a missing datasheet line can close
    'circuit:diode-orientation:D1': 'unverified',  # LED cathode mark against the footprint
    'circuit:scenarios': 'unverified',  # AP2114 states no VOUT limit for a bench 3.6 V on J3
    'circuit:part-evidence': 'unverified',
    'usb:backfeed-when-on': 'unverified',  # the declared Moderate risk of state 6
}


class Result(unittest.TestCase):
    def test_rows(self):
        board = build()
        board.check()  # every pad bound, every rail sourced; raises on a problem
        found = {row['id']: row for row in findings(board, board.power_tree())}
        self.assertEqual({k: r['status'] for k, r in found.items() if r['status'] != 'pass'}, OPEN_ROWS)
        for key in ('circuit:linear-supply-range:U1', 'circuit:no-path:5V+VBUS', 'circuit:no-path:3V3+VBUS',
                    'circuit:pull:J1.A5', 'circuit:pull:J1.B5', 'circuit:pull:U2.3', 'circuit:decoupled:U1',
                    'circuit:decoupled:U2', 'limit:highest', 'limit:lowest', 'dissipation:U1', 'source-capacity'):
            self.assertEqual(found[key]['status'], 'pass', key)

    def test_open_items_are_declared(self):
        ids = {item['id'] for item in build().intent['requirements']}
        self.assertLessEqual({'fit:breadboard', 'usb:backfeed-when-on', 'esd:receptacle', 'label:outputs',
                              'load:3v3-overload', 'review:person'}, ids)


# ---- Part 2: design arithmetic ----

LOAD_A = 0.2 + 0.15 + 0.003  # J2, J3, LED (power tree)


class Arithmetic(unittest.TestCase):
    def test_headroom_at_usb_minimum(self):
        at_u1 = 4.75 - LOAD_A * 0.135 - 0.02  # U2 RDS(on) max, copper allowance
        self.assertGreaterEqual(at_u1, 4.68)  # the input_min_v the contract uses
        self.assertGreaterEqual(at_u1, 3.3 * 1.02 + 0.75)  # AP2114: VOUT high end + dropout at 1 A
        self.assertLess(at_u1, 3.399 + 1.3)  # why the AMS1117 was not taken

    def test_regulator_heat(self):
        self.assertLessEqual((5.5 - 3.3) * 0.15 * 128 + 40, 110)  # theta-JA 128 C/W, 40 C ambient

    def test_current_limit_window(self):  # DS41186 p.10, R_LIM 56k 1 %
        highest = 31033 / (56 * 0.99) ** 1.031 / 1e3
        lowest = 28955 / (56 * 1.01) ** 1.075 / 1e3
        self.assertLess(highest, 0.5)  # every USB port gives 500 mA
        self.assertGreater(lowest, LOAD_A)


# ---- Part 3: mutations ----

# U2 replaced by the same part without its enable: IN and OUT always joined, as a plain FET or a fuse would be.
U2_ALWAYS_ON = replace(bp.U2_MODEL, props={**bp.U2_MODEL.props, 'passes': [dict(a='vin', b='out', ohms=0.135)]})


def limit_rows(r_lim):
    """Statuses of the current-limit rows with R_LIM fitted as `r_lim` (they are judged from the part value)."""
    part = Board.part

    def fitted(self, ref, value, *args, **kwargs):
        return part(self, ref, r_lim if ref == 'R_LIM' else value, *args, **kwargs)

    with mock.patch.object(Board, 'part', fitted):
        board = build()
    found = {row['id']: row['status'] for row in findings(board, board.power_tree())}
    return found['limit:highest'], found['limit:lowest']


class Mutations(unittest.TestCase):
    """Each mistake turns its row from pass to fail; `also` lists the other rows it changes, as measured."""

    def test_rd_on_wrong_net(self):  # the charger would not see a sink
        flips(self, build, rewire('R_CC1.2', '5V'), 'circuit:pull:J1.A5', to='fail', also=ALSO['rd_on_5v'])

    def test_rd_value_wrong(self):  # 51k instead of 5.1k: VBUS never turns on
        flips(self, build, set_value('R_CC2', '51k'), 'circuit:pull:J1.B5', to='fail')

    def test_enable_pull_missing(self):  # SW1 open would leave EN floating
        flips(self, build, rewire('R_EN.1', None), 'circuit:pull:U2.3', to='fail', also=ALSO['enable_pull_missing'])

    def test_limit_resistor_wrong(self):  # 22k: about 1.3 A, more than a port gives; 100k: too little for the loads
        self.assertEqual(limit_rows('56k'), ('pass', 'pass'))
        self.assertEqual(limit_rows('22k')[0], 'fail')
        self.assertEqual(limit_rows('100k')[1], 'fail')

    def test_switch_that_does_not_block(self):
        flips(self, build, model('U2', U2_ALWAYS_ON), 'circuit:no-path:5V+VBUS', to='fail',
              also=ALSO['u2_always_on'])

    def test_regulator_input_and_output_exchanged(self):
        flips(self, build, swap_pads('U1', '2', '3'), 'circuit:linear-supply-range:U1', to='fail',
              also=ALSO['regulator_swapped'])

    def test_output_capacitor_too_small(self):
        flips(self, build, set_value('C_OUT', '1uF'), 'circuit:decoupled:U1', to='fail')


ALSO = {  # filled from the measured behaviour; a change here is a change of behaviour
    'rd_on_5v': ('circuit:no-path:3V3+VBUS', 'circuit:no-path:5V+VBUS', 'circuit:part-evidence'),
    'enable_pull_missing': ('circuit:mode:off:level:EN',),  # EN floats with SW1 open
    'u2_always_on': ('circuit:no-path:3V3+VBUS',),
    'regulator_swapped': ('circuit:decoupled:U1', 'circuit:part-evidence', 'circuit:scenarios'),
}


if __name__ == '__main__':
    unittest.main()
