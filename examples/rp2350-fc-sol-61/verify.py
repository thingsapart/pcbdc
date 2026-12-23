"""Repeatable source, procurement and saved-layout checks for this example.

Run through the bridge: verify.py, or verify.py --saved after publication.
These tests verify declared structure and catch broken protection wiring.
They do not promote unreviewed evidence to reviewed or replace bench tests.

Parts
  1. Project and circuit helpers
  2. Regression and mutation checks
  3. Independent saved-board check
"""

from pathlib import Path
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True

from pcbdc.project import Project
from pcbdc.circuit import evaluate, netlists
from pcbdc.circuit.testing import remove, swap_pads, rewire, set_value
from pcbdc import jlc


# ---- Part 1: project and circuit helpers ----

ROOT = Path(__file__).resolve().parent
PROJECT = Project.open(ROOT)


def build():
    with PROJECT.activate():
        return PROJECT.module('rp2350_fc').build()


def rows(board, mutation=None):
    netlist = netlists(board)[0]
    if mutation is not None:
        netlist = mutation(netlist)
    return {r['id']: r for r in evaluate(netlist, board.intent)}


# ---- Part 2: regression and mutation checks ----

class FlightControllerChecks(unittest.TestCase):
    def setUp(self):
        self.board = build()

    def test_four_layers_and_centered_imu(self):
        self.assertEqual(self.board.layers, 4)
        imu = self.board.components['U3'].placement
        self.assertEqual((imu.x, imu.y), (23, 23))

    def test_every_pin_has_an_explicit_decision(self):
        for ref, part in self.board.components.items():
            self.assertEqual(set(part.pin_map), set(part.connections), ref)

    def test_battery_sense_is_behind_protection(self):
        c = self.board.components
        self.assertEqual(c['R_VT'].connections['1'].name, 'VP')
        self.assertEqual(c['R_VT'].value, '180k')
        self.assertEqual(c['R_VB'].value, '10k')
        self.assertLess(45.4 * 10 / 190, 3.0)

    def test_crystal_has_drive_resistor_and_load(self):
        c = self.board.components
        self.assertEqual(c['R_XOUT'].value, '1k')
        self.assertEqual(c['C_X2'].connections['1'].name, 'XOUT_R')
        self.assertNotEqual(rows(self.board)['circuit:crystal-load:Y1']['status'], 'fail')

    def assert_broken(self, mutation, row):
        self.assertIn(rows(self.board)[row]['status'], ('pass', 'unverified'))
        changed = rows(self.board, mutation)[row]
        self.assertEqual(changed['status'], 'fail', changed['reason'])

    def test_reversed_usb_diode_is_detected(self):
        self.assert_broken(swap_pads('D2', '1', '2'), 'circuit:diode-orientation:D2')

    def test_reversed_battery_fet_is_detected(self):
        self.assert_broken(swap_pads('Q_REV', '2', '3'), 'circuit:reverse-polarity:Q_REV')

    def test_removed_cc_resistor_is_detected(self):
        self.assert_broken(remove('R_CC1'), 'circuit:pull:J1.A5')

    def test_wrong_divider_is_detected(self):
        self.assert_broken(set_value('R_VT', '100k'), 'circuit:divider:VBAT_SENSE')

    def test_wrong_or_diode_is_detected(self):
        self.assert_broken(swap_pads('D_OR', '1', '2'), 'circuit:supply-or:SYS')

    def test_usb_cannot_share_peripheral_supply(self):
        c = self.board.components
        self.assertEqual(c['J3'].connections['1'].name, '5V')
        self.assertEqual(c['U6'].connections['1'].name, 'SYS')
        self.assertEqual(c['D_OR'].connections['1'].name, 'SYS')
        self.assertEqual(c['D_OR'].connections['2'].name, '5V')

    def test_esd_return_is_isolated_from_host_vbus(self):
        c = self.board.components
        self.assertEqual(c['U7'].connections['5'].name, 'SYS')
        self.assertEqual(c['C_ESD'].connections['1'].name, 'SYS')
        self.assertEqual(c['R_VBUS_T'].connections['1'].name, 'VBUS')
        self.assertEqual(c['R_VBUS_B'].connections['1'].name, 'VBUS_SENSE')
        self.assertEqual(c['R_VBUS_T'].value, '4.7k')
        self.assertEqual(c['R_VBUS_B'].value, '4.7k')

    def test_catalogue_identities(self):
        con = jlc.connect()
        try:
            for ref, part in self.board.components.items():
                if part.exclude_from_bom:
                    continue
                code = part.procurement['lcsc']
                records = jlc.get(con, code)
                self.assertEqual(len(records), 1, (ref, code))
                self.assertEqual(records[0]['mfr'], part.procurement['mpn'], ref)
        finally:
            con.close()


# ---- Part 3: independent saved-board check ----

def saved_check():
    from pcbdc.check import kicad_cli
    import json
    import tempfile
    with tempfile.TemporaryDirectory(prefix='fc-drc-') as folder:
        report = Path(folder) / 'drc.json'
        subprocess.run([kicad_cli(), 'pcb', 'drc', '--format', 'json', '-o', str(report),
                        str(ROOT / 'rp2350_fc.kicad_pcb')], check=True)
        data = json.loads(report.read_text())
        errors = [v for v in data['violations'] if v['severity'] == 'error']
        assert not errors, errors
        assert not data['unconnected_items'], data['unconnected_items']
        print('Saved KiCad board: zero DRC errors and zero unconnected items')


if __name__ == '__main__':
    saved = '--saved' in sys.argv
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(FlightControllerChecks))
    if result.wasSuccessful() and saved:
        saved_check()
    raise SystemExit(0 if result.wasSuccessful() else 1)
