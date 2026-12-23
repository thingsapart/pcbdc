# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The filter at a pin (pcbdc/circuit/filters.py) and what the scenarios make of an event that passes: against hand figures,
and against a network integrated step by step. The board is the one of test_circuit_scenarios: a 100k/10k divider."""

import math
import unittest

from pcbdc.board import DesignError
from pcbdc.circuit import Graph, capacitor, diode, ic, link, port, resistor, switch
from pcbdc.circuit.filters import Filter, filter_at, said_time
from pcbdc.circuit.scenarios import ROW
from pcbdc.circuit.testing import flips
from pcbdc.circuit.testing import model as remodel
from tests.test_circuit_scenarios import ADC, pack, result, sensing

CAP = capacitor(1, 2, farads=100e-9, tol=0.1)
PIN = dict(ADC, abs_max_unpowered=4.0)  # normal operation is fine with the board off as well: only events are left
TAU = 1e6 / 11 * 90e-9 / 10  # 100k and 10k in parallel, 90 nF: 0.818 ms


def board(*parts, cap=CAP, lasts=None, adc=PIN, before_diode=True, **states):
    """The divider with a capacitor at the ADC pin and a pack that surges for `lasts` seconds."""
    parts = ((('C4', cap, ('SENSE', 'GND')),) if cap else ()) + parts
    b, n, s = sensing(before_diode=before_diode, adc=adc, parts=parts)
    states = states or dict(normal=(6.6, 25.2), absent=None, surge=45.4)
    s.outside('J1.1', 'pack', reason='6S', lasts_s=lasts and dict(surge=lasts), **states)
    return b


def adc(b):
    row, pins = result(b)
    return row, pins['U1.adc']


class TheLaw(unittest.TestCase):
    def test_there_and_back(self):
        f = Filter(1e3, 1e-6, ('R1',), ('C1',))
        self.assertAlmostEqual(f.volts_after(0, 5, 1e-3), 5 * (1 - math.exp(-1)))
        self.assertAlmostEqual(f.time_to(0, 5, f.volts_after(0, 5, 3e-4)), 3e-4)
        self.assertAlmostEqual(f.time_to(2, -5, f.volts_after(2, -5, 3e-4)), 3e-4)  # downwards
        self.assertEqual((f.time_to(4, 5, 3), f.time_to(0, 5, 6), f.time_to(0, 5, 5)), (0, math.inf, math.inf))

    def test_times_are_rounded_down(self):
        self.assertEqual(
            [said_time(t) for t in (1.3925e-3, 0.0299, 5e-5, 2, 0)], ['1.3 ms', '29 ms', '50 us', '2 s', '0 s']
        )

    def test_never_slower_than_the_network(self):
        """45 V through a diode and 1k to a node with 4k7 to ground, 10k on to the pin, 22k there to ground: integrated."""
        ra, rb, r1, r2, c, vf = 1e3, 4.7e3, 10e3, 22e3, 100e-9, 0.4

        def between(source, v):
            """The node between, while the pin is at v: the diode conducts or blocks."""
            on = ((source - vf) / ra + v / r1) / (1 / ra + 1 / rb + 1 / r1)
            return on if on < source - vf else (v / r1) / (1 / rb + 1 / r1)

        def settled(source):
            v = 0.0
            for _ in range(400):
                v = between(source, v) * r2 / (r1 + r2)
            return v

        start, end = settled(12.0), settled(45.0)
        f, v, step = Filter(1 / (1 / r1 + 1 / r2), c, ('R1', 'R2'), ('C1',)), start, 2e-7
        for i in range(1, 40001):
            v += step / c * ((between(45.0, v) - v) / r1 - v / r2)
            if i % 1000 == 0:
                self.assertGreaterEqual(f.volts_after(start, end, i * step), v - 1e-3)
        self.assertAlmostEqual(v, end, places=1)


class InTheRow(unittest.TestCase):
    def test_without_a_duration_it_fails_and_names_the_time(self):
        row, pin = adc(board())
        self.assertEqual((row['status'], pin['volts'][1]), ('fail', round(45.4 / 11, 4)))
        start, end = 25.2 / 11, 45.4 / 11
        self.assertAlmostEqual(
            pin['holds']['seconds'], TAU * math.log((end - start) / (end - 3.8)), delta=2e-6
        )  # 1.41 ms
        self.assertEqual(pin['holds']['states'], dict(pack='surge', board='on'))
        self.assertIn(
            'C4 keeps it below 3.8 V for the first 1.4 ms of pack surge, board on: if that is over sooner',
            row['reason'],
        )

    def test_a_short_event_passes_and_a_long_one_does_not(self):
        row, pin = adc(board(lasts=50e-6))
        self.assertEqual((row['status'], pin['answered']), ('pass', True), row['reason'])
        volts = 45.4 / 11 - 20.2 / 11 * math.exp(-50e-6 / TAU)  # 2.40 V
        said = f'U1.adc gets no further than {volts:.3g} V behind C4, pack surge, board on, over after 50 us'
        self.assertIn(said, row['evidence']['checks'][0]['note'])
        row, pin = adc(board(lasts=5e-3))
        self.assertEqual(row['status'], 'fail')
        self.assertIn('for the first 1.4 ms', row['reason'])

    def test_downwards(self):
        states = dict(normal=(6.6, 25.2), reversed=-25.2)
        b, _, s = sensing(adc=PIN, parts=(('C4', CAP, ('SENSE', 'GND')),))
        s.outside('J1.1', 'pack', reason='t', **states)
        self.assertNotIn('holds', adc(b)[1])  # reversed is no event unless the author says that it passes
        for seconds, status in ((50e-6, 'pass'), (5e-3, 'fail')):
            b, _, s = sensing(adc=PIN, parts=(('C4', CAP, ('SENSE', 'GND')),))
            s.outside('J1.1', 'pack', reason='t', lasts_s=dict(reversed=seconds), **states)
            row, _ = adc(b)
            self.assertEqual(row['status'], status, row['reason'])
        self.assertIn('C4 keeps it above -0.5 V for the first', row['reason'])

    def test_two_events_may_follow_each_other(self):
        def both(seconds):
            parts = (
                ('C4', CAP, ('SENSE', 'GND')),
                ('J3', None, ('AUX', 'GND')),
                ('R3', resistor(1, 2, ohms=100e3), ('AUX', 'SENSE')),
            )
            b, _, s = sensing(adc=PIN, parts=parts)
            pack_ = dict(normal=(6.6, 25.2), surge=45.4)
            s.outside('J1.1', 'pack', reason='t', lasts_s=dict(surge=seconds), **pack_)
            s.outside('J3.1', 'aux', reason='t', lasts_s=dict(surge=seconds), normal=5.0, surge=30.0)
            return adc(b)[0]['evidence']['checks'][0]['note']

        f = Filter(1 / (1 / 100e3 + 1 / 10e3 + 1 / 100e3), 90e-9, (), ())
        end = f.ohms * (45.4 + 30) / 100e3
        volts = f.volts_after(f.ohms * 30.2 / 100e3, end, 2e-4)  # 3.29 V: both durations, one after the other
        self.assertIn(f'no further than {volts:.3g} V behind C4, aux surge, pack surge', both(1e-4))

    def test_a_tolerance_is_needed_to_pass_and_not_to_fail(self):
        row, _ = adc(board(cap=capacitor(1, 2, farads=100e-9), lasts=50e-6))
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('C4 decides how fast the pin follows: state tol=', row['reason'])
        self.assertIn(
            'C4 (tol= not stated) keeps it below', adc(board(cap=capacitor(1, 2, farads=100e-9)))[0]['reason']
        )

    def test_a_missing_limit_is_asked_for_at_the_volts_reached(self):
        limits = dict(
            leak_ua=0.0, abs_min=-0.5, abs_max_unpowered=4.0
        )  # 2.4 V is below the 3.3 V supply: no limit needed
        self.assertEqual(adc(board(adc=limits, lasts=50e-6))[0]['status'], 'pass')
        self.assertIn('abs_max=', adc(board(adc=limits, lasts=5e-3))[0]['reason'])

    def test_a_start_that_cannot_be_solved(self):
        """Without the pack a chip of unknown leakage is all there is at VBAT; its contact is lower than with the pack."""
        chip = ic(dict(vdd=port(1, 'supply', abs_max=5.5), gnd=port(2, 'ground'), io=port(3, 'input', abs_max=60.0)))
        parts = (('U7', chip, ('3V3', 'GND', 'VBAT')),)
        row, pin = adc(board(*parts, lasts=50e-6))
        self.assertEqual(pin['status'], 'pass', row['reason'])
        row, pin = adc(board(*parts, lasts=50e-6, absent=None, surge=45.4))  # and nothing to compare it with
        self.assertIn('do not say where U1.adc starts from', pin['reason'])

    def test_nowhere_to_start_from(self):
        row, _ = adc(board(lasts=50e-6, surge=45.4))
        self.assertEqual(row['status'], 'fail')
        self.assertIn(
            'lasts_s does not help: the other states of pack do not say where U1.adc starts from', row['reason']
        )

    def test_what_cannot_be_declared(self):
        for lasts in (dict(surge=0), dict(surge='1 ms'), dict(burst=1e-3), dict(absent=1e-3)):
            _, _, s = sensing()
            with self.assertRaisesRegex(DesignError, 'lasts_s gives seconds'):
                s.outside('J1.1', 'pack', reason='t', absent=None, surge=45, lasts_s=lasts)
        _, _, s = sensing()
        pack(s)
        self.assertNotIn('lasts_s', s.data['sources'][-1])  # a board that says nothing compiles as before

    def test_mutations(self):
        build = lambda: board(lasts=50e-6)  # noqa: E731
        flips(
            self,
            build,
            remodel('C4', capacitor(1, 2, farads=1e-9, tol=0.1)),
            ROW,
            to='fail',
            says=['U1.adc', 'pack surge'],
        )


class NothingToRelyOn(unittest.TestCase):
    """Whatever else stores or feeds: the DC solution stands, and the row says why."""

    def fails(self, words, *parts, **options):
        row, _ = adc(board(*parts, lasts=50e-6, **options))
        self.assertEqual(row['status'], 'fail')
        self.assertIn(f'lasts_s does not help: {words}', row['reason'])

    def test_a_second_capacitor_goes_on_feeding_the_pin(self):
        bulk = ('C5', capacitor(1, 2, farads=10e-6, tol=0.2), ('VP', 'GND'))
        self.fails('C5 behind the resistors stays charged after the event', bulk, before_diode=False)
        self.assertEqual(
            adc(board(bulk, lasts=50e-6))[0]['status'], 'pass'
        )  # ahead of the diode the pin is not behind it

    def test_other_ways_into_the_pin(self):
        self.fails('no capacitor to ground is at SENSE', cap=None)
        self.fails('C6 joins SENSE to 3V3, not to ground', ('C6', CAP, ('SENSE', '3V3')))
        self.fails('D6 feeds SENSE past its resistors', ('D6', diode(a=1, k=2, vf=(0.3, 0.7)), ('SENSE', '3V3')))

    def test_reasons_at_a_net(self):
        def reason(*rows):
            b = board(*rows)
            graph = Graph(b.circuit.netlist())
            found = filter_at(graph, 'SENSE', {'VBAT', 'GND', '3V3'})
            return found if isinstance(found, str) else found.resistors

        self.assertEqual(reason(), ('R1', 'R2'))
        coil = link(1, 2, ohms=1.0, henries=1e-6)
        self.assertEqual(reason(('L6', coil, ('SENSE', 'VBAT'))), 'L6 is an inductor')
        self.assertEqual(reason(('S6', switch(1, 2), ('SENSE', 'VBAT'))), 'S6 may switch during the event')
        self.assertEqual(reason(('R6', link(1, 2), ('SENSE', 'VBAT'))), 'R6 has no fixed value above 0')


if __name__ == '__main__':
    unittest.main()
