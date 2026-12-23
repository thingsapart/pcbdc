# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Counterexamples for fixed linear supply envelopes, evidence and wiring."""

from dataclasses import replace
import unittest

from pcbdc import circuit
from pcbdc.board import Board
from pcbdc.functions import Part
from pcbdc.board import At, DesignError
from pcbdc.circuit import Evidence, linear_supply
from pcbdc.circuit.testing import model, rewire, strip_evidence


def build(vmin=3.9, vmax=4.2, load=0.2, drop=0.05):
    b = Board('supply-fixture', layers=2)
    nets = {n: b.net(n) for n in ('VIN', 'OUT', 'GND')}
    b.add(Part('LDO-1', 'Fixture:LDO', (1, 2, 3), untyped=(1, 2, 3)), 'U1', At(0, 0), 'power').pins(
        **{'1': nets['VIN'], '2': nets['GND'], '3': nets['OUT']}
    )
    b.sourcing('U1', manufacturer='Fixture', mpn='LDO-1')
    ev = Evidence(
        'Fixture',
        'LDO-1',
        'Fixture',
        source='placeholder bounds for counterexamples',
        reviewed='test fixture',
        checked=('pads', 'electrical'),
    )
    b.device(
        'U1',
        linear_supply(
            vin=1,
            gnd=2,
            out=3,
            output_v=3.3,
            tolerance=0.02,
            dropout_max_v=0.3,
            current_max_a=0.5,
            dissipation_max_w=0.4,
            quiescent_max_a=0.0001,
            input_max_v=6.0,
            evidence=ev,
        ),
    )
    b.expect.linear_supply_range(
        device='U1',
        input='VIN',
        output='OUT',
        return_net='GND',
        input_min_v=vmin,
        input_max_v=vmax,
        required_min_v=3.135,
        required_max_v=3.63,
        load_a=load,
        distribution_drop_v=drop,
    )
    return b


def row(b, mutate=None):
    n = circuit.netlists(b)[0]
    rows = circuit.evaluate(mutate(n) if mutate else n, b.intent)
    return next(r for r in rows if r['id'] == 'circuit:linear-supply-range:U1')


class SupplyIntegrity(unittest.TestCase):
    def test_supported_envelope(self):
        r = row(build())
        self.assertEqual(r['status'], 'pass', r['reason'])

    def test_impossible_input_fails_without_dropout_data(self):
        b = build(vmin=3.15)
        dev = b.circuit.devices['U1']
        props = dict(dev.props)
        props.pop('dropout_max_v')
        r = row(b, model('U1', replace(dev, props=props)))
        self.assertEqual(r['status'], 'fail')
        self.assertIn('cannot maintain regulation', r['reason'])

    def test_dropout_and_output_drop_fail(self):
        self.assertEqual(row(build(vmin=3.5))['status'], 'fail')
        self.assertIn('delivered regulated range', row(build(drop=0.2))['reason'])

    def test_current_and_thermal_limits(self):
        r = row(build(load=0.6))
        self.assertEqual(r['status'], 'fail')
        self.assertIn('current', r['reason'])
        self.assertIn('dissipation', r['reason'])

    def test_unknown_load_is_not_zero(self):
        self.assertEqual(row(build(load=None))['status'], 'unverified')

    def test_missing_bounds_and_evidence_do_not_pass(self):
        b = build()
        dev = b.circuit.devices['U1']
        for prop in ('dropout_max_v', 'current_max_a', 'dissipation_max_w', 'quiescent_max_a', 'input_max_v'):
            props = dict(dev.props)
            props.pop(prop)
            self.assertEqual(row(b, model('U1', replace(dev, props=props)))['status'], 'unverified', prop)
        self.assertEqual(row(b, strip_evidence('U1', 'electrical'))['status'], 'unverified')
        self.assertEqual(row(b, strip_evidence('U1', 'pads'))['status'], 'unverified')

    def test_wiring_failure_overrides_missing_evidence(self):
        b = build()

        def change(n):
            return rewire('U1.2', 'OUT')(strip_evidence('U1')(n))

        self.assertEqual(row(b, change)['status'], 'fail')

    def test_population_scope_rejects_typo_and_missing_required_part(self):
        b = build()
        b.assemblies = ['with', 'without']
        b.components['U1'].population = 'with'
        b.expect.population_pin_on('U1.1', net='VIN', variants=['with'])
        rows = circuit.findings(b, variant='without')
        self.assertEqual(next(r for r in rows if r['id'] == 'circuit:population-pin-on:U1.1')['status'], 'pass')
        n = circuit.netlists(b, variant='with')[0]
        n.parts['U1']['populated'] = False
        rows = circuit.evaluate(n, b.intent)
        self.assertEqual(next(r for r in rows if r['id'] == 'circuit:population-pin-on:U1.1')['status'], 'fail')
        b.expect.population_pin_on('U1.2', net='GND', variants=['typo'])
        rows = circuit.findings(b, variant='with')
        self.assertEqual(next(r for r in rows if r['id'] == 'circuit:population-pin-on:U1.2')['status'], 'fail')

    def test_pin_pool_lost_pin_serializes_and_missing_evidence_is_preserved(self):
        import json

        b = build()
        b.expect.pin_pool(pins=['U1.1', 'U1.3'], nets=['VIN', 'OUT'], allow_unconnected=False)
        n = rewire('U1.3', None)(circuit.netlists(b)[0])
        rows = circuit.evaluate(n, b.intent)
        r = next(r for r in rows if r['id'].startswith('circuit:pin-pool:'))
        self.assertEqual(r['status'], 'fail')
        json.dumps(r, sort_keys=True)

    def test_envelope_validation(self):
        for kw in (dict(vmin=float('nan')), dict(vmin=5), dict(load=-1), dict(drop=-0.1)):
            self.assertEqual(row(build(**kw))['status'], 'fail')
        for kw in (dict(output_v=-1), dict(tolerance=1), dict(dropout_max_v=float('inf'))):
            args = dict(vin=1, out=3, gnd=2, output_v=3.3, tolerance=0.02)
            args.update(kw)
            with self.assertRaises(DesignError):
                linear_supply(**args)


if __name__ == '__main__':
    unittest.main()
