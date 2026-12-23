# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Counterexamples for switching supplies (switching_supply, switching_supply_range), battery chargers (charger,
battery, charge_limits) and enable thresholds in a mode (m.expect.enabled). Each fixture passes as built; each
test changes one fact (the envelope, a resistor, a model property, the wiring, the evidence) and asserts the row
that must move. Placeholder parts and bounds, written for these tests."""

import unittest
from dataclasses import replace

from pcbdc import circuit
from pcbdc.board import At, Board, DesignError
from pcbdc.circuit import Evidence, battery, charger, linear_supply, resistor, switching_supply, thermistor
from pcbdc.circuit.testing import model, rewire, strip_evidence
from pcbdc.functions import Part

SUPPLY = 'circuit:switching-supply-range:U1'
CHARGE = 'circuit:charge-limits:U2'


def ev(mpn):
    return Evidence(
        'Fixture', mpn, 'Fixture', source='placeholder bounds for tests', reviewed='test fixture',
        checked=('pads', 'electrical'),
    )  # fmt: skip


def _part(b, ref, mpn, pads, nets):
    b.add(Part(mpn, f'Fixture:{mpn}', pads, untyped=pads), ref, At(0, 0), 'power').pins(
        **{str(pad): b.nets[net] for pad, net in zip(pads, nets)}
    )
    b.sourcing(ref, manufacturer='Fixture', mpn=mpn)


def _resistor(b, ref, a, z, value, tol=0.01):
    b.add(Part(value, 'Fixture:R', (1, 2), untyped=(1, 2), kind='resistor'), ref, At(0, 0), 'power').pins(
        **{'1': b.nets[a], '2': b.nets[z]}
    )
    if tol is not None:
        b.device(ref, resistor(tol=tol))


def buck(vmin=4.5, vmax=5.5, load=0.5, required=(3.2, 3.45), upper='45.3k', lower='10k', **props):
    """VIN -> U1 (buck, adjustable: 0.6 V reference) -> SW; R1 from 3V3 to FB, R2 from FB to GND: 3.318 V."""
    b = Board('buck-fixture', layers=2)
    for net in ('VIN', 'SW', '3V3', 'FB', 'GND'):
        b.net(net)
    _part(b, 'U1', 'BUCK-1', (1, 2, 3, 4, 5), ('VIN', 'GND', 'SW', 'FB', 'VIN'))
    _resistor(b, 'R1', '3V3', 'FB', upper)
    _resistor(b, 'R2', 'FB', 'GND', lower)
    bounds = dict(
        topology='buck', vin=1, gnd=2, sw=3, fb=4, en=5, vref_v=0.6, vref_tol=0.01,
        input_min_v=2.7, input_max_v=6.0, output_min_v=0.6, output_max_v=5.5, current_max_a=1.0, headroom_v=0.5,
        frequency_hz=(1.8e6, 2.6e6), on_time_min_s=60e-9, off_time_min_s=80e-9, duty_max=1.0,
        enable_on_v=1.2, enable_off_v=0.4, uvlo_max_v=2.6, evidence=ev('BUCK-1'),
    )  # fmt: skip
    bounds.update(props)
    b.device('U1', switching_supply(**{k: v for k, v in bounds.items() if v is not None}))
    b.expect.switching_supply_range(
        device='U1', input='VIN', output='3V3', return_net='GND', input_min_v=vmin, input_max_v=vmax,
        required_min_v=required[0], required_max_v=required[1], load_a=load,
    )  # fmt: skip
    return b


def charging(r_prog='2k', r_tol=0.01, temperature=(0, 45), ts='thermistor', sensor=None, **props):
    """VBUS -> U2 (resistor-programmed linear charger: I = 1000 / R, 10 %; 4.2 V, 0.75 %) -> VBAT; R3 on PROG; TS
    on a thermistor RT1 to GND (or tied off with a fixed resistor, or to the pack connector J1)."""
    b = Board('charger-fixture', layers=2)
    for net in ('VBUS', 'VBAT', 'PROG', 'TS', 'GND'):
        b.net(net)
    _part(b, 'U2', 'CHG-1', (1, 2, 3, 4, 5), ('VBUS', 'VBAT', 'GND', 'PROG', 'TS'))
    _resistor(b, 'R3', 'PROG', 'GND', r_prog, r_tol)
    if ts == 'thermistor':
        _resistor(b, 'RT1', 'TS', 'GND', '10k', None)
        b.device('RT1', thermistor(r25=10e3, beta=3435, tol=0.01, beta_tol=0.01, source='placeholder NTC'))
    elif ts == 'fixed':
        _resistor(b, 'R4', 'TS', 'GND', '10k')
    elif ts == 'pack':
        _part(b, 'J1', 'CONN-3', (1, 2, 3), ('VBAT', 'GND', 'TS'))
    model_ = dict(
        vin=1, bat=2, gnd=3, prog=4, ts=5, prog_k=1000.0, prog_tol=0.1, regulation_v=4.2, regulation_tol=0.0075,
        evidence=ev('CHG-1'),
    )  # fmt: skip
    model_.update(props)
    b.device('U2', charger(**{k: v for k, v in model_.items() if v is not None}))
    pack = battery(
        charge_voltage_max_v=4.25, charge_current_max_a=0.6, temperature_c=temperature, evidence=ev('PACK-1')
    )
    b.expect.charge_limits(device='U2', supply='VBUS', battery='VBAT', return_net='GND', pack=pack, sensor=sensor)
    return b


def row(b, id, mutate=None):
    n = circuit.netlists(b)[0]
    return next(r for r in circuit.evaluate(mutate(n) if mutate else n, b.intent) if r['id'] == id)


def without(ref, b, *names):
    dev = b.circuit.devices[ref]
    return model(ref, replace(dev, props={k: v for k, v in dev.props.items() if k not in names}))


class SwitchingSupply(unittest.TestCase):
    def test_supported_envelope(self):
        r = row(buck(), SUPPLY)
        self.assertEqual(r['status'], 'pass', r['reason'])
        output = next(c for c in r['evidence']['checks'] if c['what'] == 'output')
        self.assertAlmostEqual(output['output_low_v'], 0.6 * 0.99 * (1 + 45.3 * 0.99 / (10 * 1.01)), places=5)
        self.assertIn('loop stability, ripple', r['reason'])

    def test_divider_and_tolerances_decide_the_output(self):
        self.assertIn('does not fit required', row(buck(upper='47k'), SUPPLY)['reason'])
        self.assertEqual(row(buck(required=(3.25, 3.45)), SUPPLY)['status'], 'fail')  # 1 % resistors widen it
        b = buck()
        b.device('R1', resistor())  # tolerance not stated: unverified, never assumed
        r = row(b, SUPPLY)
        self.assertEqual(r['status'], 'unverified')
        self.assertIn('R1: its tolerance is not stated', r['reason'])

    def test_topology(self):
        self.assertIn('a buck cannot deliver', row(buck(vmin=3.3), SUPPLY)['reason'])
        self.assertIn('output maximum plus headroom', row(buck(vmin=3.7), SUPPLY)['reason'])
        boost = buck(topology='boost', vmin=2.7, vmax=3.6, required=(3.2, 3.4))
        self.assertIn('a boost cannot deliver', row(boost, SUPPLY)['reason'])
        self.assertEqual(row(buck(topology='buck-boost', vmin=2.7, vmax=4.2), SUPPLY)['status'], 'pass')

    def test_input_uvlo_current_and_timing(self):
        self.assertIn('operating maximum', row(buck(vmax=6.5, input_max_v=6.0), SUPPLY)['reason'])
        self.assertIn('UVLO', row(buck(vmin=4.5, uvlo_max_v=4.6), SUPPLY)['reason'])
        self.assertIn('exceeds its output current', row(buck(load=1.5), SUPPLY)['reason'])
        self.assertIn('shortest on-time', row(buck(vmax=5.5, on_time_min_s=300e-9), SUPPLY)['reason'])
        self.assertIn('maximum duty', row(buck(duty_max=0.7), SUPPLY)['reason'])
        r = row(buck(frequency_hz=None), SUPPLY)
        self.assertEqual(r['status'], 'unverified')
        self.assertIn('frequency_hz', r['reason'])

    def test_missing_bounds_and_evidence_do_not_pass(self):
        b = buck()
        for prop in ('input_min_v', 'input_max_v', 'uvlo_max_v', 'current_max_a', 'headroom_v'):
            self.assertEqual(row(b, SUPPLY, without('U1', b, prop))['status'], 'unverified', prop)
        self.assertEqual(row(buck(load=None), SUPPLY)['status'], 'unverified')
        self.assertEqual(row(b, SUPPLY, strip_evidence('U1', 'electrical'))['status'], 'unverified')
        failing = buck(vmin=3.3)  # a failure outranks missing evidence
        self.assertEqual(row(failing, SUPPLY, strip_evidence('U1'))['status'], 'fail')

    def test_enable_wiring(self):
        self.assertEqual(row(buck(vmin=4.5, enable_on_v=4.6), SUPPLY)['status'], 'fail')
        self.assertIn('never turns on', row(buck(), SUPPLY, rewire('U1.5', 'GND'))['reason'])
        r = row(buck(), SUPPLY, rewire('U1.5', 'SW'))
        skipped = next(c for c in r['evidence']['checks'] if c['what'] == 'enable')
        self.assertIn("m.expect.enabled('U1')", skipped['skipped'])

    def test_enabled_in_a_mode(self):
        b = buck()
        on = b.circuit.mode('on').rail(b.nets['VIN'], 5.0, tol=0.1).rail(b.nets['GND'], 0)
        on.expect.enabled('U1')
        on.expect.enabled('U1', on=False, id='off')
        rows = {r['id']: r for r in circuit.findings(b)}
        self.assertEqual(rows['circuit:mode:on:enabled:U1']['status'], 'pass')
        self.assertEqual(rows['off']['status'], 'fail')
        self.assertIn('not below VIL 0.4 V of U1.en', rows['off']['reason'])

    def test_an_enable_held_by_resistors_needs_its_input_current(self):
        """EN from VIN through a 100k / 100k divider: without the EN input current the node cannot be solved and the
        row says which fact is missing; with it (or an internal pull-down) the mode decides."""

        def divided(**props):
            b = buck(**props)
            b.net('EN')
            b.components['U1'].connections['5'] = b.nets['EN']
            for ref, a, z in (('R3', 'VIN', 'EN'), ('R4', 'EN', 'GND')):
                _resistor(b, ref, a, z, '100k', tol=None)
                b.sourcing(ref, manufacturer='Fixture', mpn='R-100K')
                b.device(ref, resistor(tol=0.01, evidence=ev('R-100K')))
            on = b.circuit.mode('on').rail(b.nets['VIN'], 5.0, tol=0.1).rail(b.nets['GND'], 0)
            on.expect.enabled('U1')
            return {r['id']: r for r in circuit.findings(b)}['circuit:mode:on:enabled:U1']

        unknown = divided()
        self.assertEqual(unknown['status'], 'unverified')
        self.assertIn('enable_leak_ua= (its largest EN input current, microamps) or enable_pulldown_ohms= in '
                      'switching_supply(...) of U1', unknown['reason'])  # fmt: skip
        self.assertEqual(divided(enable_leak_ua=1.0)['status'], 'pass')  # 2.25 V less 50 mV at the low corner
        self.assertEqual(divided(enable_pulldown_ohms=100e3)['status'], 'pass')  # 1.5 V at the low corner
        self.assertEqual(divided(enable_pulldown_ohms=20e3)['status'], 'fail')  # 0.64 V: below VIH 1.2 V
        with self.assertRaises(DesignError):
            switching_supply(topology='buck', vin=1, gnd=2, sw=3, output_v=3.3, tolerance=0.02, enable_leak_ua=1)
        with self.assertRaises(DesignError):
            linear_supply(vin=1, out=2, gnd=3, output_v=3.3, tolerance=0.02, enable_pulldown_ohms=1e5)
        ldo = linear_supply(vin=1, out=2, gnd=3, en=4, output_v=3.3, tolerance=0.02, enable_on_v=1.2,
                            enable_leak_ua=0.5)  # fmt: skip
        self.assertEqual(ldo.props['ports']['en']['leak_ua'], 0.5)

    def test_decoupled_accepts_the_kind(self):
        b = buck()
        b.expect.decoupled(device='U1')
        self.assertIn(
            'not decoupled', row(b, 'circuit:decoupled:U1')['reason']
        )  # no capacitor yet: judged, not refused

    def test_constructor_validation(self):
        base = dict(vin=1, gnd=2, sw=3)
        for wrong in (
            dict(topology='flyback', output_v=3.3, tolerance=0.02),
            dict(),  # neither fixed nor adjustable
            dict(output_v=3.3, tolerance=0.02, fb=4, vref_v=0.6, vref_tol=0.01),
            dict(output_v=3.3, tolerance=1.5),
            dict(output_v=3.3, tolerance=0.02, input_min_v=6, input_max_v=5),
            dict(output_v=3.3, tolerance=0.02, enable_on_v=1.2),  # thresholds without the pad
        ):
            with self.assertRaises(DesignError, msg=wrong):
                switching_supply(**{'topology': 'buck', **base, **wrong})


class Reverse(unittest.TestCase):
    """USB on 5V, the pack on VBAT, a buck between them and an LDO behind: does anything get back into the pack?"""

    def board(self, buck_diode=None, ldo_diode=None, topology='buck'):
        b = Board('reverse-fixture', layers=2)
        for net in ('VBAT', 'VBUS', 'SW', '5V', '3V3', 'GND'):
            b.net(net)
        out = dict(output_v=5.0, tolerance=0.02)
        step = switching_supply(topology=topology, vin=1, gnd=2, sw=3, out=4, body_diode=buck_diode, **out,
                                evidence=ev('BUCK-2'))  # fmt: skip
        _part(b, 'U1', 'BUCK-2', (1, 2, 3, 4), ('VBAT', 'GND', 'SW', '5V'))
        b.device('U1', step)
        b.add(
            Part('10uH', 'Fixture:L', (1, 2), untyped=(1, 2), device=circuit.link(evidence=ev('L-1'))),
            'L1',
            At(0, 0),
            'power',
        ).pins(**{'1': b.nets['SW'], '2': b.nets['VBAT' if topology == 'boost' else '5V']})
        b.sourcing('L1', manufacturer='Fixture', mpn='L-1')
        _part(b, 'D1', 'D-1', (1, 2), ('VBUS', '5V'))
        b.device('D1', circuit.diode(a=1, k=2, vf=(0.2, 0.5), evidence=ev('D-1')))
        _part(b, 'U2', 'LDO-2', (1, 2, 3), ('5V', 'GND', '3V3'))
        b.device('U2', linear_supply(vin=1, gnd=2, out=3, output_v=3.3, tolerance=0.02, body_diode=ldo_diode,
                                     evidence=ev('LDO-2')))  # fmt: skip
        b.rail(*(b.nets[n] for n in ('VBAT', 'VBUS', '5V', '3V3', 'GND')))
        return b

    def path(self, a, z, via_rails=False, avoid=(), **kwargs):
        b = self.board(**kwargs)
        b.expect.no_path(b.nets[a], b.nets[z], via_rails=via_rails, avoid=avoid, id='row')
        return next(r for r in circuit.findings(b) if r['id'] == 'row')

    def test_an_unstated_body_diode_never_passes(self):
        row = self.path('5V', 'VBAT')
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('state body_diode= in switching_supply(...) of U1', row['reason'])
        self.assertEqual(self.path('VBUS', 'VBAT', via_rails=True)['status'], 'unverified')
        row = self.path('3V3', 'VBAT', via_rails=True, buck_diode=True)  # the LDO decides, and says nothing
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('of U2', row['reason'])

    def test_a_stated_body_diode_conducts_through_the_whole_chain(self):
        row = self.path('VBUS', 'VBAT', via_rails=True, buck_diode=True)
        self.assertEqual(row['status'], 'fail')
        for step in ('D1', 'L1', 'U1 body'):
            self.assertIn(step, row['reason'])
        self.assertEqual(self.path('3V3', '5V', ldo_diode=True)['status'], 'fail')

    def test_what_blocks_or_does_not_lie_on_a_path_passes(self):
        self.assertEqual(self.path('5V', 'VBAT', buck_diode=False)['status'], 'pass')
        self.assertEqual(self.path('5V', 'VBUS')['status'], 'pass')  # D1 blocks; no body diode leads to VBUS
        self.assertEqual(self.path('VBUS', 'VBAT')['status'], 'pass')  # without via_rails a path stops at 5V
        self.assertEqual(self.path('5V', 'VBAT', avoid=('U1',))['status'], 'pass')  # asked of the other parts only

    def test_a_boost_feeds_its_output_when_off(self):
        def boosted(diode):
            b = self.board(buck_diode=diode, topology='boost')
            b.expect.no_path(b.nets['VBAT'], b.nets['5V'], id='row')
            return next(r for r in circuit.findings(b) if r['id'] == 'row')['status']

        self.assertEqual([boosted(d) for d in (None, True, False)], ['unverified', 'fail', 'pass'])

    def test_only_a_bool(self):
        with self.assertRaises(DesignError):
            self.board(buck_diode='body')


class Charging(unittest.TestCase):
    def test_supported_charger(self):
        r = row(charging(), CHARGE)
        self.assertEqual(r['status'], 'pass', r['reason'])
        current = next(c for c in r['evidence']['checks'] if c['what'] == 'charge-current')
        self.assertAlmostEqual(current['current_high_a'], 1000 * 1.1 / (2000 * 0.99), places=5)
        self.assertIn('RT1', r['reason'])

    def test_programmed_current_against_the_pack(self):
        r = row(charging(r_prog='1.8k'), CHARGE)  # 0.556 A nominal, 0.617 A at worst: above 0.6 A
        self.assertEqual(r['status'], 'fail')
        self.assertIn('above the pack limit', r['reason'])
        self.assertEqual(row(charging(r_tol=None), CHARGE)['status'], 'unverified')
        self.assertIn('no resistor to GND', row(charging(), CHARGE, rewire('R3.2', None))['reason'])

    def test_regulation_voltage(self):
        self.assertIn('above the pack limit 4.25 V', row(charging(regulation_tol=0.02), CHARGE)['reason'])
        self.assertEqual(row(charging(regulation_v=None), CHARGE)['status'], 'unverified')

    def test_temperature_sense(self):
        r = row(charging(ts='fixed'), CHARGE)
        self.assertEqual(r['status'], 'fail')
        self.assertIn('it is tied off', r['reason'])
        self.assertIn('tied off to GND', row(charging(), CHARGE, rewire('U2.5', 'GND'))['reason'])
        self.assertEqual(row(charging(ts='pack', sensor='J1.3'), CHARGE)['status'], 'pass')
        self.assertIn('no temperature-sense input', row(charging(), CHARGE, _no_ts)['reason'])
        self.assertEqual(row(charging(ts='fixed', temperature=None), CHARGE)['status'], 'pass')  # not required

    def test_register_defaults(self):
        regs = dict(prog=None, prog_k=None, prog_tol=None, programmed='registers')
        r = row(charging(**regs), CHARGE)
        self.assertEqual(r['status'], 'unverified')
        self.assertIn('lives in registers', r['reason'])
        self.assertEqual(row(charging(**regs, default_current_a=0.5), CHARGE)['status'], 'pass')
        self.assertEqual(row(charging(**regs, default_current_a=1.0), CHARGE)['status'], 'fail')

    def test_input_limit_bounds_the_current(self):
        regs = dict(prog=None, prog_k=None, prog_tol=None, programmed='registers')
        limited = dict(input_limit_a=0.4, input_max_v=5.5, battery_min_v=3.0)  # 0.733 A > 0.6 A
        for kw, status in ((dict(limited, input_limit_a=0.3), 'pass'), (limited, 'fail')):
            b = charging(**regs)
            b.expect.charge_limits(
                device='U2', supply='VBUS', battery='VBAT', return_net='GND', id='limited', sensor=None,
                pack=battery(charge_voltage_max_v=4.25, charge_current_max_a=0.6, temperature_c=(0, 45),
                             evidence=ev('PACK-1')), **kw,
            )  # fmt: skip
            r = row(b, 'limited')
            self.assertEqual(r['status'], status, r['reason'])
            said = r['reason'] if status == 'fail' else str([c.get('note') for c in r['evidence']['checks']])
            self.assertIn('by the input limit', said)
        b = charging()  # a resistor-programmed charger: the lower of its setting and the bound
        b.expect.charge_limits(
            device='U2', supply='VBUS', battery='VBAT', return_net='GND', id='both', sensor=None, input_limit_a=0.2,
            input_max_v=5.0, battery_min_v=3.0, pack=battery(charge_voltage_max_v=4.25, charge_current_max_a=0.4,
                                                              temperature_c=(0, 45), evidence=ev('PACK-1')),
        )  # fmt: skip
        self.assertEqual(row(b, 'both')['status'], 'pass')  # 0.55 A programmed, 0.333 A by the bound
        b = charging()
        b.expect.charge_limits(
            device='U2', supply='VBUS', battery='VBAT', return_net='GND', id='part', input_limit_a=0.2,
            pack=battery(charge_voltage_max_v=4.25, charge_current_max_a=0.6, evidence=ev('PACK-1')),
        )  # fmt: skip
        self.assertIn('together', row(b, 'part')['reason'])

    def test_pack_evidence(self):
        b = charging()
        b.expect.charge_limits(
            device='U2', supply='VBUS', battery='VBAT', return_net='GND', id='unreviewed',
            pack=battery(charge_voltage_max_v=4.25, charge_current_max_a=0.6,
                         evidence=Evidence('Fixture', 'PACK-2', 'pack', source='pack label')),
        )  # fmt: skip
        r = row(b, 'unreviewed')
        self.assertEqual(r['status'], 'unverified')
        self.assertIn('PACK-2 are not reviewed', r['reason'])
        with self.assertRaises(DesignError):
            battery(charge_voltage_max_v=4.2, charge_current_max_a=0.5, temperature_c=(45, 0), evidence=ev('P'))


def _no_ts(netlist):
    dev = netlist.devices['U2']
    ports = {k: v for k, v in dev.props['ports'].items() if k != 'ts'}
    roles = {k: v for k, v in dev.roles.items() if k != 'ts'}
    return model('U2', replace(dev, roles=roles, props=dict(dev.props, ports=ports)))(netlist)


if __name__ == '__main__':
    unittest.main()
