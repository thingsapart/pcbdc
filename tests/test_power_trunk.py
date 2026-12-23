# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Trunk/branch ampacity: copper shared by several power branches carries their summed current
(max over modes), overrides by amps or diversity, and the current-based width share."""

import json
import types
import unittest

from pcbdc import power_audit
from pcbdc.audits import audit_power_width_currents, audit_power_widths, current_width_share
from pcbdc.power_audit import ConductorGraph, audit_power, ipc2221_current, ipc2221_width, trunk_flows

MM = 1_000_000
RISE = 20
ALLOWED_03 = ipc2221_current(0.3e-3 * 35e-6, RISE, True)  # a long 0.3 mm F.Cu track


class P:
    def __init__(self, x, y):
        self.x, self.y = x, y


class Track:
    def __init__(self, a, b, width_mm, net='V'):
        self.a, self.b, self.w, self.net = P(a[0] * MM, a[1] * MM), P(b[0] * MM, b[1] * MM), round(width_mm * MM), net

    def GetStart(self):
        return self.a

    def GetEnd(self):
        return self.b

    def GetWidth(self):
        return self.w

    def GetLayer(self):
        return 0


class Via:
    pass


class Pad:
    pass


class FakeGraph(ConductorGraph):
    """Real ampacity on stand-in tracks; paths come from a table {target pin: objects}."""

    def __init__(self, items, routes):
        self.pcb = types.SimpleNamespace(PCB_VIA=Via, PCB_TRACK=Track, PAD=Pad)
        self.items, self.routes = items, routes
        self.thickness, self.layers = [35e-6, 35e-6], {0: 0}
        self.design = {'layers': [{'name': 'F.Cu'}, {'name': 'B.Cu'}]}
        self.rho, self.plating = 1.72e-8, 18e-6
        self.adjacency, self.neck, self.unmodeled_contacts = {}, {}, set()

    def path(self, a, b, layers):
        if a == b:
            return dict(status='path-bound', resistance_ohm=0.0, objects=[])
        return dict(status='path-bound', resistance_ohm=0.01, objects=list(self.routes[(b['ref'], b['pin'])]))


ITEMS = {
    'ps': Pad(),
    'pa': Pad(),
    'pb': Pad(),
    'trunk': Track((0, 0), (10, 0), 0.3),
    'ta': Track((10, 0), (20, 0), 1.0),
    'tb': Track((10, 0), (10, 10), 1.0),
    'par': Track((0, 1), (10, 1), 0.3),
}  # parallel copper beside the trunk, on no chosen path


def design(loads, branches=None, routes=None, trunks=None):
    """Source J1.1 feeds loads on one net 'V'. loads {pin ref: {mode: amps}}."""
    refs = ['J1', *loads]
    nodes = [dict(id='S', kind='source', pin=dict(ref='J1', pin='1'), capacity_a=10)]
    nodes += [
        dict(
            id=r,
            kind='load',
            pin=dict(ref=r, pin='1'),
            loads={m: dict(peak_a=a, continuous_a=a) for m, a in modes.items()},
        )
        for r, modes in loads.items()
    ]
    modes = sorted({m for v in loads.values() for m in v})
    branches = branches or [dict(id='S->' + r, **{'from': 'S'}, to=r, layers=['F.Cu']) for r in loads]
    tree = dict(
        modes=modes,
        nominal_v=5.0,
        nodes=nodes,
        branches=branches,
        environment=dict(ambient_c=40, rise_c=RISE, max_c=105, via_plating_mm=0.018),
    )
    intent = dict(
        frozen_inputs=[dict(sha256='x', value=dict(routing=dict(power_tree=dict(trees=dict(T=tree)))))],
        requirements=[dict(id='ampacity', check='power-audit')],
        ampacity=[dict(id='ampacity')],
        power_trunks=trunks or [],
    )
    return dict(
        intent_json=json.dumps(intent),
        nets=[dict(name='V')],
        components=[dict(reference=r) for r in refs],
        pads=[dict(component=i, number='1', net=0) for i in range(len(refs))],
        layers=[dict(name='F.Cu', copper_thickness_nm=35000), dict(name='B.Cu', copper_thickness_nm=35000)],
        rules=dict(board_thickness_nm=1_600_000),
    ), routes


ROUTES = {('U1', '1'): ['ps', 'trunk', 'ta', 'pa'], ('U2', '1'): ['ps', 'trunk', 'tb', 'pb']}


def run(d, routes=ROUTES):
    original = power_audit.ConductorGraph
    power_audit.ConductorGraph = lambda *args: FakeGraph(ITEMS, routes)
    try:
        return audit_power(None, d)
    finally:
        power_audit.ConductorGraph = original


def ampacity(result):
    return next(r for r in result['requirements'] if r['id'] == 'ampacity')


class TrunkFlows(unittest.TestCase):
    def test_sum_on_shared_objects_and_one_count_per_path(self):
        flows = trunk_flows({'a': ['t', 'x', 'x'], 'b': ['t', 'y']}, {'a': 0.5, 'b': 0.7}, {})
        self.assertAlmostEqual(flows['t']['carried_a'], 1.2)
        self.assertTrue(flows['t']['trunk'])
        self.assertAlmostEqual(flows['x']['carried_a'], 0.5)  # repeated in one path: counted once
        self.assertFalse(flows['x']['trunk'])

    def test_same_net_ancestor_is_not_charged_twice(self):
        # S->A carries A's downstream current (which includes B); A->B shares the stub at A.
        flows = trunk_flows({'A': ['t', 'stub'], 'B': ['stub', 'tb']}, {'A': 1.0, 'B': 0.4}, {'B': {'A'}})
        self.assertAlmostEqual(flows['stub']['carried_a'], 1.0)
        self.assertFalse(flows['stub']['trunk'])


class TrunkAudit(unittest.TestCase):
    def test_shared_trunk_is_charged_the_sum(self):
        each = 0.6 * ALLOWED_03
        result = run(design({'U1': {'on': each}, 'U2': {'on': each}})[0])
        req = ampacity(result)
        self.assertEqual(req['status'], 'unverified')
        bad = [s for s in req['samples'] if s['status'] != 'sufficient']
        self.assertEqual(len(bad), 2)
        self.assertTrue(all(s['copper_class'] == 'trunk' and s['shared_by'] == 2 for s in bad))
        self.assertAlmostEqual(bad[0]['current_a'], 2 * each)
        self.assertAlmostEqual(bad[0]['branch_current_a'], each)
        tb = req['trunk_branch']
        self.assertEqual((tb['failing_trunk_samples'], tb['failing_branch_samples']), (2, 0))
        self.assertEqual(tb['worst_trunk']['shared_by'], 2)
        self.assertEqual(tb['worst_trunk']['size_mm'], 0.3)
        self.assertIn('trunk of V shared by 2 branches', req['reason'])

    def test_loads_in_different_modes_are_not_summed(self):
        each = 0.9 * ALLOWED_03
        req = ampacity(run(design({'U1': {'a': each, 'b': 0}, 'U2': {'a': 0, 'b': each}})[0]))
        self.assertEqual(req['status'], 'pass')
        self.assertAlmostEqual(req['trunk_branch']['worst_trunk']['carried_a'], round(each, 4), places=4)

    def test_override_by_amps_and_by_diversity(self):
        each = 0.6 * ALLOWED_03
        loads = {'U1': {'on': each}, 'U2': {'on': each}}
        req = ampacity(run(design(loads, trunks=[dict(net='V', amps=0.9 * ALLOWED_03, reason='r')])[0]))
        self.assertEqual(req['status'], 'pass')
        self.assertEqual(req['trunk_branch']['overrides_used'], ['V'])
        self.assertIn('override', req['reason'])
        req = ampacity(run(design(loads, trunks=[dict(net='V', diversity=0.7, reason='r')])[0]))
        self.assertEqual(req['status'], 'pass')
        self.assertAlmostEqual(req['trunk_branch']['worst_trunk']['carried_a'], round(0.7 * 2 * each, 4), places=4)
        self.assertEqual(req['trunk_branch']['worst_trunk']['override'], 'diversity')
        # Never below the largest single branch through the trunk.
        req = ampacity(run(design(loads, trunks=[dict(net='V', amps=0.01, reason='r')])[0]))
        self.assertAlmostEqual(req['trunk_branch']['worst_trunk']['carried_a'], round(each, 4), places=4)
        with self.assertRaises(Exception):
            power_audit.trunk_overrides(dict(power_trunks=[dict(net='V', diversity=1.5)]))
        self.assertEqual(
            run(design(loads, trunks=[dict(net='V', amps=1, diversity=0.5)])[0])['status'], 'unsupported-model'
        )

    def test_branch_only_object_matches_the_path_bound(self):
        current = 0.8 * ALLOWED_03
        sample = ampacity(run(design({'U1': {'on': current}})[0]))['samples'][0]
        g = FakeGraph(ITEMS, ROUTES)
        self.assertAlmostEqual(sample['allowed_a'], g.ampacity(ROUTES[('U1', '1')], RISE)['allowed_a'])
        self.assertAlmostEqual(sample['current_a'], current)
        self.assertEqual((sample['copper_class'], sample['status']), ('branch', 'sufficient'))

    def test_chain_branch_is_not_double_charged(self):
        # S->U1 then U1->U2 on the same net: U1's branch already carries U2's current.
        each = 0.45 * ALLOWED_03
        branches = [
            dict(id='S->U1', **{'from': 'S'}, to='U1', layers=['F.Cu']),
            dict(id='U1->U2', **{'from': 'U1'}, to='U2', layers=['F.Cu']),
        ]
        routes = {
            ('U1', '1'): ['ps', 'trunk', 'pa'],
            ('U2', '1'): ['pa', 'trunk', 'tb', 'pb'],
        }  # chosen paths overlap on the trunk
        req = ampacity(run(*design({'U1': {'on': each}, 'U2': {'on': each}}, branches=branches, routes=routes)))
        self.assertEqual(req['status'], 'pass')
        self.assertAlmostEqual(req['trunk_branch']['worst_branch']['carried_a'], round(2 * each, 4), places=4)
        self.assertEqual(req['trunk_branch']['trunk_objects'], 0)

    def test_width_share_by_required_width(self):
        each = 0.6 * ALLOWED_03
        d = design({'U1': {'on': each}, 'U2': {'on': each}})[0]
        result = run(d)
        segments = {
            'V': [
                (t.a.x, t.a.y, t.b.x, t.b.y, t.w, 0) for t in (ITEMS['trunk'], ITEMS['ta'], ITEMS['tb'], ITEMS['par'])
            ]
        }
        need = {r['x1']: r for r in result['segment_currents']}
        self.assertAlmostEqual(
            next(r for r in result['segment_currents'] if r['width_nm'] == 300000)['required_width_nm'],
            ipc2221_width(2 * each, RISE, 35e-6, True),
            delta=1,
        )
        self.assertGreater(len(need), 0)
        share = current_width_share(
            segments['V'],
            {
                (r['x1'], r['y1'], r['x2'], r['y2'], r['layer']): r['required_width_nm']
                for r in result['segment_currents']
            },
        )
        self.assertAlmostEqual(share['current_fraction'], 2 / 3)  # trunk too narrow for the sum; branches fine
        self.assertEqual(share['off_path_nm'], 10 * MM)  # parallel copper reported, not failing
        intent = json.loads(d['intent_json'])
        intent['power_widths'] = [dict(id='width:V', net='V', min_fraction=0.8)]
        intent['power_width_currents'] = [dict(id='width-current:V', net='V', min_fraction=0.6)]
        d2 = dict(d, intent_json=json.dumps(intent), nets=[dict(name='V', preferred_width_nm=300000)])
        old = audit_power_widths(d2, segments, result['segment_currents'])[0]
        self.assertEqual((old['status'], old['fraction']), ('pass', 1.0))  # preferred-width verdict unchanged
        self.assertAlmostEqual(old['current_fraction'], 2 / 3)
        new = audit_power_width_currents(d2, segments, result['segment_currents'])[0]
        self.assertEqual(new['status'], 'pass')
        self.assertEqual(audit_power_width_currents(d2, segments, None)[0]['status'], 'unverified')


def charger_forest(load_a, charge_a=0.9, limit_a=1.0):
    """USB 5 V -> charger (input limit, 90 %) -> SYS 4 V node E -> load L and sink input A -> BAT B (charge).
    The battery tree declares the reverse path B -> A, which marks A->B as a storage sink."""

    def node(i, kind, **extra):
        return dict(id=i, kind=kind, pin=dict(ref='U', pin=i), **extra)

    def load(a):
        return {m: dict(peak_a=a, continuous_a=a) for m in ('on',)}

    usb = dict(
        modes=['on'],
        nominal_v=5.0,
        nodes=[
            node('S', 'source', capacity_a=3),
            node('E', 'junction'),
            node('L', 'load', loads=load(load_a)),
            node('A', 'junction'),
            node('B', 'load', loads=load(charge_a)),
        ],
        branches=[
            dict(
                id='chg',
                kind='converter',
                input_v=5.0,
                output_v=4.0,
                efficiency=0.9,
                input_limit_a=limit_a,
                **{'from': 'S'},
                to='E',
            ),
            dict(id='EL', **{'from': 'E'}, to='L', layers=['F.Cu']),
            dict(id='EA', **{'from': 'E'}, to='A', layers=['F.Cu']),
            dict(id='fet', kind='converter', input_v=4.0, output_v=4.0, efficiency=1.0, **{'from': 'A'}, to='B'),
        ],
    )
    battery = dict(
        modes=['on'],
        nominal_v=4.0,
        nodes=[node('B', 'source', capacity_a=3), node('A', 'load', loads=load(0))],
        branches=[
            dict(id='bfet', kind='converter', input_v=4.0, output_v=4.0, efficiency=1.0, **{'from': 'B'}, to='A')
        ],
    )
    return dict(trees=dict(usb=usb, battery=battery))


class EnergyConservation(unittest.TestCase):
    CAP = 1.0 * 5.0 * 0.9 / 4.0  # 1.125 A at the SYS node

    def flows(self, load_a):
        forest = charger_forest(load_a)
        detail = {}
        currents = power_audit.mode_flows(
            forest['trees']['usb'], 'on', power_audit.storage_sinks(forest)['usb'], detail
        )[3]
        return currents, detail

    def test_storage_sink_is_recognised_by_the_reverse_converter(self):
        self.assertEqual(power_audit.storage_sinks(charger_forest(0.1))['usb'], {('A', 'B')})
        one = charger_forest(0.1)
        del one['trees']['battery']
        self.assertEqual(power_audit.storage_sinks(one), {'usb': set()})

    def test_capped_entry_limits_shared_copper(self):
        flows = trunk_flows({'a': ['t', 'x'], 'b': ['t', 'y']}, {'a': 0.8, 'b': 0.7}, {}, cap=1.0)
        self.assertAlmostEqual(flows['t']['carried_a'], 1.0)
        self.assertAlmostEqual(flows['x']['carried_a'], 0.8)

    def test_uncapped_nets_unchanged(self):
        witnesses, current = {'a': ['t', 'x'], 'b': ['t', 'y']}, {'a': 0.8, 'b': 0.7}
        self.assertEqual(trunk_flows(witnesses, current, {}), trunk_flows(witnesses, current, {}, None, None, {}))
        tree = design({'U1': {'on': 0.5}, 'U2': {'on': 0.7}})[0]
        (_, forest), _ = power_audit.power_forests(tree)
        detail = {}
        currents = power_audit.mode_flows(
            forest['trees']['T'], 'on', power_audit.storage_sinks(forest).get('T'), detail
        )[3]
        self.assertAlmostEqual(currents['S'], 1.2)
        self.assertEqual(detail, dict(caps={}, storage={}))

    def test_charge_sink_yields_to_loads(self):
        currents, detail = self.flows(0.5)  # 0.625 A of cap left: charge limited to it
        self.assertAlmostEqual(currents['B'], self.CAP - 0.5)
        self.assertAlmostEqual(currents['E'], self.CAP)
        self.assertAlmostEqual(detail['storage']['A']['shortfall_a'], 0.0)
        currents, _ = self.flows(0.1)  # room for the full charge current
        self.assertAlmostEqual(currents['B'], 0.9)
        self.assertAlmostEqual(currents['E'], 1.0)

    def test_shortfall_routed_from_the_second_source(self):
        currents, detail = self.flows(1.6)
        item = detail['storage']['A']
        self.assertAlmostEqual(currents['B'], 0.0)  # no charging while the loads exceed the cap
        self.assertAlmostEqual(item['shortfall_a'], 1.6 - self.CAP)
        self.assertAlmostEqual(detail['caps']['E'], self.CAP)
        short = item['shortfall_a']
        flows = trunk_flows(
            {'A': ['exit', 'pin'], 'L': ['exit', 'load']},
            {'A': currents['A'] + short, 'L': currents['L']},
            {},
            cap=detail['caps']['E'],
            shortfall={'A': short},
        )
        self.assertAlmostEqual(flows['exit']['carried_a'], self.CAP)  # converter exit carries the cap
        self.assertAlmostEqual(flows['pin']['carried_a'], short)  # sink pins carry the cell's top-up
        self.assertAlmostEqual(flows['load']['carried_a'], 1.6)  # load copper carries the whole load

    def test_audit_charges_the_capped_net(self):
        forest = charger_forest(1.6)
        routes = {('U', 'L'): ['ps', 'trunk', 'ta', 'pa'], ('U', 'A'): ['ps', 'trunk', 'tb', 'pb']}
        intent = dict(
            frozen_inputs=[dict(sha256='x', value=dict(routing=dict(power_tree=forest)))],
            requirements=[dict(id='ampacity', check='power-audit')],
            ampacity=[dict(id='ampacity')],
        )
        for tree in forest['trees'].values():
            tree['environment'] = dict(ambient_c=40, rise_c=RISE, max_c=105, via_plating_mm=0.018)
        d = dict(
            intent_json=json.dumps(intent),
            nets=[dict(name='V'), dict(name='BAT'), dict(name='IN')],
            components=[dict(reference='U')],
            pads=[dict(component=0, number=p, net=dict(S=2, B=1).get(p, 0)) for p in 'SELAB'],
            layers=[dict(name='F.Cu', copper_thickness_nm=35000), dict(name='B.Cu', copper_thickness_nm=35000)],
            rules=dict(board_thickness_nm=1_600_000),
        )
        result = run(d, routes)
        self.assertNotEqual(result['status'], 'unsupported-model', result.get('diagnostic'))
        usb = [s for s in ampacity(result)['samples'] if s['tree'] == 'usb']
        self.assertAlmostEqual(max(s['current_a'] for s in usb if s['branch'] == 'EA'), self.CAP)  # shared exit
        el = [s for s in usb if s['branch'] == 'EL']
        self.assertAlmostEqual(max(s['branch_current_a'] for s in el), 1.6)  # the load keeps its whole current
        self.assertAlmostEqual(max(s['current_a'] for s in el), self.CAP)  # governed by the narrow shared exit


class BoardApi(unittest.TestCase):
    def test_power_trunk_and_width_current_declarations(self):
        from pcbdc.board import Board, DesignError

        b = Board('t', 20, 20, 2, root='.')
        v = b.net('V')
        b.power_trunk(v, diversity=0.6, reason='loads interleave')
        self.assertEqual(b.intent['power_trunks'], [dict(net='V', reason='loads interleave', diversity=0.6)])
        for kwargs in (
            dict(amps=1, diversity=0.5, reason='r'),
            dict(reason='r'),
            dict(diversity=1.5, reason='r'),
            dict(amps=-1, reason='r'),
            dict(amps=1, reason=''),
        ):
            with self.assertRaises(DesignError):
                b.power_trunk(b.net('W'), **kwargs)
        with self.assertRaises(DesignError):
            b.power_trunk(v, amps=2, reason='again')
        b.power_width_current(v, reason='warning only')
        self.assertEqual(b.intent['power_width_currents'][0]['id'], 'width-current:V')
        self.assertEqual(b.intent['requirements'][-1]['check'], 'power-width-current')
        self.assertEqual(b.intent['requirements'][-1]['cls'], 'soft')


if __name__ == '__main__':
    unittest.main()
