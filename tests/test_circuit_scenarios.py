# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Scenarios (pcbdc/circuit/scenarios.py): what every IC pin sees in every state of the outside, against hand figures.
The board is the fault that asked for it: a battery divider ahead of the input diode, whose ADC pin goes to -2.3 V when
the pack is reversed while the row for the diode, and one with a voltage the author typed in, both pass."""

import unittest
from unittest.mock import patch

from pcbdc import circuit
from pcbdc.board import At, Board, DesignError
from pcbdc.circuit import Evidence, connector, diode, ic, port, resistor, switch, tvs, with_limits
from pcbdc.circuit.report import collect, coverage, markdown
from pcbdc.circuit.scenarios import ROW, judge_pin
from pcbdc.circuit.testing import flips, model as remodel, rewire
from pcbdc.functions import Part

ADC = dict(leak_ua=0.0, abs_max=3.8, abs_min=-0.5, abs_max_over_supply=0.5)
IO = dict(leak_ua=0.0, abs_max=5.5, abs_min=-0.5)


def model(device):
    """The same device with evidence that covers it."""
    from dataclasses import replace

    return replace(
        device, evidence=Evidence('M', 'X', 'fixture', source='sheet', reviewed='test', checked=('pads', 'electrical'))
    )


def sensing(before_diode=True, adc=ADC, io=IO, clamp=45.0, parts=(), outside=True):
    """J1 pack -> D1 -> VP (U2 regulator, D2 TVS); a 100k/10k divider to U1.adc from the pack, or from VP; J2 -> U1.rx."""
    b = Board('scenarios', layers=2)
    n = {name: b.net(name) for name in ('VBAT', 'VP', '3V3', 'GND', 'SENSE', 'RX')}
    mcu = ic(
        dict(
            vdd=port(1, 'supply', abs_max=4.0),
            gnd=port(2, 'ground'),
            adc=port(3, 'input', **adc),
            rx=port(4, 'input', **io),
        )
    )
    reg = ic(dict(vin=port(1, 'supply', abs_max=60.0), gnd=port(2, 'ground'), out=port(3, 'supply', abs_max=6.0)))
    rows = [
        ('J1', connector((1, 2)), ('VBAT', 'GND')), ('J2', connector((1, 2)), ('RX', 'GND')),
        ('D1', diode(a=2, k=1, style='schottky', vf=(0.3, 0.5)), ('VP', 'VBAT')),
        ('D2', tvs(a=2, k=1, v_r=28.0, v_clamp=clamp), ('VP', 'GND')),
        ('R1', resistor(1, 2, ohms=100e3), ('VBAT' if before_diode else 'VP', 'SENSE')),
        ('R2', resistor(1, 2, ohms=10e3), ('SENSE', 'GND')),
        ('U1', mcu, ('3V3', 'GND', 'SENSE', 'RX')), ('U2', reg, ('VP', 'GND', '3V3')), *parts,
    ]  # fmt: skip
    for i, (ref, device, nets) in enumerate(rows):
        pads = tuple(range(1, len(nets) + 1))
        b.add(
            Part(ref, 'Fixture:X', pads, untyped=pads, device=device and model(device)), ref, At(10 * i, 0), 'x'
        ).pins(**{str(p): n[net] if net in n else n.setdefault(net, b.net(net)) for p, net in zip(pads, nets)})
        b.sourcing(ref, manufacturer='M', mpn='X')
    b.rail(n['VBAT'], n['VP'], n['3V3'], n['GND'])
    s = b.circuit.scenarios()
    s.supplies('on', {n['3V3']: 3.3})
    s.supplies('off')
    b.circuit.rail('GND', 'ground')
    if outside:
        s.outside('J2.1', 'receiver', off=0, reason='fed from this board')
    return b, n, s


def pack(s, **states):
    s.outside(
        'J1.1', 'pack', reason='6S', **(states or dict(normal=(6.6, 25.2), absent=None, reversed=-25.2, surge=45.4))
    )


def result(b):
    row = next(r for r in circuit.findings(b) if r['id'] == ROW)
    return row, {c['port']: c for c in row['evidence']['checks'] if c['what'] == 'pin'}


class TheFault(unittest.TestCase):
    def test_a_divider_ahead_of_the_input_diode_fails_in_every_way(self):
        b, n, s = sensing()
        pack(s)
        b.expect.levels(n['SENSE'], v_max=3.13)  # the author's own figure: passes
        b.expect.reverse_polarity(device='D1', input=n['VBAT'], output=n['VP'], return_net=n['GND'])
        rows = {r['id']: r for r in circuit.findings(b)}
        self.assertEqual({rows[i]['status'] for i in rows if 'levels' in i or 'reverse-polarity' in i}, {'pass'})
        row, pins = result(b)
        self.assertEqual(row['status'], 'fail')
        adc = pins['U1.adc']
        self.assertEqual(adc['volts'], [round(-25.2 / 11, 4), round(45.4 / 11, 4)])  # -2.2909, 4.1273
        self.assertIn('U1.adc (SENSE) is at -2.29 V below its -0.5 V, pack reversed, board on', row['reason'])
        self.assertIn('is at 4.13 V above its 3.8 V, pack surge, board on', row['reason'])
        self.assertIn('is at 4.13 V with its own supply off, above its 0.5 V, pack surge, board off', row['reason'])
        self.assertEqual(
            adc['failing'], 6
        )  # board on and off: surge, reversed; board off: 6.6 V (0.6 V at the pin) and 25.2 V
        self.assertEqual(pins['U2.vin']['status'], 'pass')

    def test_behind_the_diode_only_the_unpowered_chip_is_left(self):
        b, _, s = sensing(before_diode=False)
        pack(s)
        s.never({'pack': 'normal', 'board': 'off'}, reason='the regulator has no enable')
        row, pins = result(b)
        # 45 V clamped, 4.09 V: the TVS does not help the 3.8 V pin either
        self.assertIn('U1.adc (SENSE) is at 4.09 V above its 3.8 V, pack surge', row['reason'])
        self.assertNotIn('reversed', row['reason'])
        lead = row['evidence']['checks'][0]
        self.assertEqual(lead['clamps'], ['D2'])
        self.assertIn('D2 holds VP at 45 V, at its rated pulse current', lead['note'])
        self.assertIn('left out: pack normal, board off (the regulator has no enable)', lead['note'])

    def test_a_lower_clamp_and_a_pin_that_takes_it_unpowered_pass(self):
        b, _, s = sensing(before_diode=False, adc=dict(ADC, abs_max_unpowered=3.0), clamp=30.0)
        pack(s, normal=(6.6, 25.2), absent=None, reversed=-25.2, surge=45.4)
        row, pins = result(b)
        self.assertEqual((row['status'], pins['U1.adc']['answered']), ('pass', True), row['reason'])
        self.assertEqual(pins['U1.adc']['volts'], [0, 3.3])  # bounds are enough here: its own supply is the highest

    def test_the_current_through_the_pins_clamps_when_the_datasheet_allows_it(self):
        b, _, s = sensing(adc=dict(ADC, clamp_ma=1.0))  # 25.2 V through 100k: 0.25 mA
        pack(s)
        self.assertEqual(result(b)[0]['status'], 'pass')
        b, _, s = sensing(adc=dict(leak_ua=0.0, clamp_ma=1.0))  # a datasheet that states the current alone
        pack(s)
        self.assertEqual(result(b)[0]['status'], 'pass')
        b, _, s = sensing(adc=dict(ADC, clamp_ma=0.1))
        pack(s)
        self.assertEqual(result(b)[0]['status'], 'fail')

    def test_mutations(self):
        def build():
            b, _, s = sensing(before_diode=False, adc=dict(ADC, abs_max_unpowered=3.0), clamp=30.0)
            pack(s)
            return b

        flips(
            self, build, rewire('R1.1', 'VBAT'), ROW, to='fail', says=['U1.adc', 'pack reversed']
        )  # the tap ahead of D1
        flips(
            self, build, remodel('D2', None), ROW, to='fail', says=['pack surge'], also=['circuit:part-evidence']
        )  # no clamp


class MissingFacts(unittest.TestCase):
    def test_no_limit_no_pass(self):
        for adc, asked in ((dict(leak_ua=0.0, abs_max=3.8), 'abs_min='),
                           (dict(leak_ua=0.0, abs_min=-3, abs_max=5.0), 'abs_max_unpowered=')):  # fmt: skip
            b, _, s = sensing(adc=adc)
            pack(s)
            row, pins = result(b)
            self.assertNotEqual(row['status'], 'pass')
            self.assertFalse(pins['U1.adc']['answered'])
            self.assertIn(asked, row['reason'])

    def test_a_contact_nobody_described(self):
        b, _, s = sensing(before_diode=False, outside=False)
        pack(s, normal=5.0)
        row, pins = result(b)
        self.assertEqual((pins['U1.rx']['status'], pins['U1.rx']['answered']), ('unverified', False))
        self.assertIn("othing says what the equipment at J2.1 does: s.outside('J2.1'", row['reason'])

    def test_a_pad_the_model_leaves_out_and_a_part_without_a_model(self):
        b, n, s = sensing(
            parts=(('U3', ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'))), ('3V3', 'GND', 'RX')),), outside=False
        )
        pack(s, normal=5.0)
        s.outside('J2.1', 'receiver', drives=3.3, reason='t')
        self.assertIn('U3.3 (RX) is at 3.3 V', result(b)[1]['U3.3']['reason'])
        b, n, s = sensing(parts=(('X9', None, ('RX', 'VBAT')),))
        pack(s, normal=5.0)
        self.assertIn('X9 has no device model', result(b)[1]['U1.rx']['reason'])

    def test_nothing_said_is_no_pass(self):
        b, _, _ = sensing(outside=False)
        row, _ = result(b)
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('othing outside is described', row['reason'])
        # a connector without a model on a pin's net: its contacts are not even listed
        chip = ic(dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), io=port(3, 'input')))
        parts = (('U3', chip, ('3V3', 'GND', 'AUX')), ('J9', None, ('AUX', 'GND')))
        b, _, s = sensing(before_diode=False, parts=parts)
        pack(s, normal=5.0)
        self.assertIn('J9 has no device model', result(b)[1]['U3.io']['reason'])

    def test_which_supply_counts(self):
        limits = dict(abs_max_over_supply=0.5)
        self.assertEqual(judge_pin(limits, 0, 3.3, (3.3, 1.1)).kind, 'missing')
        self.assertEqual(judge_pin(limits, 0, 1.5, (3.3, 1.1)).kind, 'ok')
        self.assertEqual(judge_pin(limits, 0, 5.0, (3.3, 1.1)).kind, 'above')
        self.assertEqual(judge_pin(dict(abs_max=5.5), 0, 5.0, (0.0,)).kind, 'missing')  # 5 V tolerant, while powered
        self.assertEqual(judge_pin({}, 0, 3.3, (3.3,)).kind, 'ok')  # between its own ground and supply
        self.assertEqual(judge_pin({}, 0, 3.4, (3.3,)).kind, 'missing')

    def test_what_the_declarations_contradict(self):
        b, n, s = sensing()
        pack(s, normal=5.0)
        s.supplies('odd', {n['VP']: 5.0})
        s.outside('J1.1', 'charger', on=5.0, reason='t')
        s.never({'pack': 'upside-down'}, reason='t')
        row, _ = result(b)
        self.assertEqual(row['status'], 'fail')
        for words in (
            'VBAT is given twice, by outside charger and pack',
            'upplies odd does not say what 3V3 is',
            'ever names pack upside-down',
        ):
            self.assertIn(words, row['reason'])
        with self.assertRaisesRegex(DesignError, 'the name is taken'):
            pack(s, normal=5.0)
        with self.assertRaisesRegex(DesignError, 'lowest, highest'):
            s.outside('J2.1', 'other', drives=(5, 1), reason='t')
        with self.assertRaisesRegex(DesignError, 'reason='):
            s.outside('J2.1', 'other', reason='', drives=1)


class Ways(unittest.TestCase):
    def test_an_output_somebody_else_can_drive(self):
        b, n, s = sensing(parts=(('J4', connector((1,)), ('3V3',)),))
        pack(s, normal=5.0)
        s.outside('J4.1', 'bench', absent=None, drives=5.0, reason='a supply at the wrong setting')
        pins = result(b)[1]
        self.assertEqual(pins['U1.vdd']['volts'], [0, 5.0])  # off, 3.3 V from the board, 5 V from outside
        self.assertIn('is at 5 V above its 4 V, bench drives', pins['U1.vdd']['reason'])

    def test_a_regulator_output_nobody_gave_a_voltage(self):
        from pcbdc.circuit import linear_supply

        reg = linear_supply(vin=1, gnd=2, out=3, output_v=5.0, tolerance=0.01, dropout_max_v=0.3, current_max_a=1,
                            input_max_v=60.0, body_diode=False)  # fmt: skip
        parts = (('U3', reg, ('VP', 'GND', '5V')), ('R3', resistor(1, 2, ohms=1e6), ('5V', 'SENSE')))
        b, _, s = sensing(before_diode=False, parts=parts)
        pack(s, normal=5.0)
        s.never({'board': 'off'}, reason='t')
        self.assertIn('5V is made by U3: give its volts in s.supplies', result(b)[1]['U1.adc']['reason'])

    def test_a_switch_is_judged_open_and_closed(self):
        b, n, s = sensing(outside=False, parts=(('S1', switch(1, 2), ('RX', 'AUX')), ('J3', connector((1,)), ('AUX',))),
                          io=dict(IO, abs_max_unpowered=5.5))  # fmt: skip
        pack(s, normal=5.0)
        s.outside('J2.1', 'receiver', open=None, reason='t')
        s.outside('J3.1', 'aux', feeds=12.0, reason='t')
        self.assertIn('U1.rx (RX) is at 12 V', result(b)[0]['reason'])

    def test_an_enable_pulled_up_to_its_own_input_needs_no_limit(self):
        chip = ic(dict(vin=port(1, 'supply', abs_max=60.0), gnd=port(2, 'ground'), en=port(3, 'input')))
        parts = (('U3', chip, ('VP', 'GND', 'EN')), ('R3', resistor(1, 2, ohms=100e3), ('VP', 'EN')))
        b, _, s = sensing(before_diode=False, parts=parts)
        pack(s, normal=(6.6, 25.2), absent=None)
        self.assertEqual(result(b)[1]['U3.en']['status'], 'pass')
        parts = (*parts, ('R4', resistor(1, 2, ohms=1e3), ('EN', 'VBAT')))  # now the raw pack feeds it past the diode
        b, _, s = sensing(before_diode=False, parts=parts)
        pack(s, normal=(6.6, 25.2), absent=None)
        self.assertNotEqual(result(b)[1]['U3.en']['status'], 'pass')

    def test_too_many_combinations_are_not_judged_in_part(self):
        b, _, s = sensing()
        pack(s)
        with patch('pcbdc.circuit.scenarios.COMBINATIONS', 3):
            row, pins = result(b)
        self.assertEqual((pins['U1.adc']['status'], pins['U1.adc']['answered']), ('unverified', False))
        self.assertIn('more than 3 combinations', pins['U1.adc']['reason'])

    def test_limits_added_to_a_model(self):
        device = with_limits(ic(dict(a=port(1, 'input', vih=2.0))), {'a': dict(abs_min=-0.3)})
        self.assertEqual(device.props['ports']['a'], dict(character='input', vih=2.0, abs_min=-0.3))
        for limits in ({'b': {}}, {'a': dict(volts=1)}):
            with self.assertRaisesRegex(DesignError, 'with_limits'):
                with_limits(device, limits)


class Coverage(unittest.TestCase):
    def areas(self, b):
        return {line['area']: (line['covered'], line['total'], line['missing']) for line in coverage(b)}

    def test_answers_count_and_declarations_do_not(self):
        b, n, s = sensing()
        b.power_source('J1.1', volts=25.2, capacity_a=1, name='pack')
        b.expect.reverse_polarity(device='D1', input=n['VBAT'], output=n['VP'], return_net=n['GND'])
        b.expect.clamp_rating(device='D2', line=n['VP'], v_max=25.2)
        pack(s, normal=(6.6, 25.2))
        found = self.areas(b)
        self.assertEqual(found['source_states'], (1, 4, ['pack:absent', 'pack:reversed', 'pack:surge']))
        self.assertEqual(found['bypasses'], (0, 1, ['VBAT-R1']))
        self.assertEqual(found['clamps'], (0, 1, ['D2']))
        self.assertEqual(found['exposed'][:2], (3, 3))  # U1.adc, U1.rx, U2.vin
        b, n, s = sensing()
        b.power_source('J1.1', volts=25.2, capacity_a=1, name='pack')
        b.expect.reverse_polarity(device='D1', input=n['VBAT'], output=n['VP'], return_net=n['GND'])
        b.expect.clamp_rating(device='D2', line=n['VP'], v_max=25.2)
        s.outside('J1.1', 'pack', reason='6S', normal=25.2, reversed=-25.2, surge=50, cannot=dict(absent='soldered'))
        found = self.areas(b)
        self.assertEqual([found[a][2] for a in ('source_states', 'bypasses', 'clamps', 'exposed')], [[], [], [], []])

    def test_the_report_lists_the_pins(self):
        b, _, s = sensing()
        pack(s)
        data = collect(b)
        row = next(r for r in data['scenarios']['scenarios'] if r['pin'] == 'U1.adc')
        self.assertEqual((row['volts'], row['status']), ('-2.29 to 4.13', 'fail'))
        self.assertIn('U1.adc', markdown(data))


if __name__ == '__main__':
    unittest.main()
