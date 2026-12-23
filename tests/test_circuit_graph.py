# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Conduction graph and primitives on hand-built netlists (pcbdc/circuit/graph.py; docs/circuit/internals.md 4)."""

import json
import tempfile
import unittest
from unittest import mock

from pcbdc import circuit, pin_plan
from pcbdc.board import DesignError
from pcbdc.circuit import (
    Element,
    Evidence,
    Graph,
    Netlist,
    array,
    bjt,
    capacitor,
    connector,
    diode,
    ic,
    link,
    nmos,
    pmos,
    port,
    resistor,
    spec,
    switch,
    worst,
)
from pcbdc.circuit import graph as graph_module
from pcbdc.circuit.graph import describe, part
from pcbdc.circuit.testing import refit, remove, rewire, set_value, strip_evidence, swap_pads

RAILS = {'GND': 'ground', '3V3': 'supply', 'VIN': 'supply'}


def ev(mpn, **more):
    return Evidence('Maker', mpn, 'SOT-23', source='datasheet', reviewed='name 2026-11-23', checked=('pads',), **more)


def nfet(**more):
    return nmos(g=1, s=2, d=3, evidence=ev('NFET'), **more)


def pfet():
    return pmos(g=1, s=2, d=3, evidence=ev('PFET'))


def P(value, pads, mpn=None, **more):
    return part(value, pads, fitted=dict(mpn=mpn) if mpn else None, **more)


def R(value, a, b):
    return part(value, {1: a, 2: b})


def netlist(parts, devices, rails=RAILS, **more):
    devices = {**{ref: resistor() for ref, p in parts.items() if ref.startswith('R')}, **devices}
    return Netlist('t', parts, rails=rails, devices=devices, **more)


def pulldown():
    """Q1 pulls OUT to GND while CTRL is high; R1 pulls OUT up, R2 holds the gate low."""
    return netlist(
        dict(
            Q1=P('NFET', {1: 'CTRL', 2: 'GND', 3: 'OUT'}, 'NFET'),
            R1=R('10k', '3V3', 'OUT'),
            R2=R('100k', 'CTRL', 'GND'),
        ),
        dict(Q1=nfet()),
    )


def pair(q3=None):
    """Back-to-back p-channel pair with common sources on CAP_MID between VBUS_A and VBUS_B."""
    return netlist(
        dict(
            Q2=P('PFET', {1: 'CAP_GATE', 2: 'CAP_MID', 3: 'VBUS_A'}, 'PFET'),
            Q3=P('PFET', q3 or {1: 'CAP_GATE', 2: 'CAP_MID', 3: 'VBUS_B'}, 'PFET'),
            R1=R('100k', 'CAP_GATE', 'CAP_MID'),
        ),
        dict(Q2=pfet(), Q3=pfet()),
        rails={'GND': 'ground'},
    )


def steps(check):
    return [(s['ref'], s['element'], s['pad_in'], s['pad_out'], s['node_out']) for s in check['path']]


class Elements(unittest.TestCase):
    def kinds(self, g, ref):
        return [(e.kind, e.a, e.b, e.tags) for e in g.elements if e.ref == ref]

    def test_body_diode_runs_source_to_drain_in_n_and_drain_to_source_in_p(self):
        g = Graph(
            netlist(
                dict(QN=P('N', {1: 'G', 2: 'S', 3: 'D'}), QP=P('P', {1: 'G', 2: 'S', 3: 'D'})),
                dict(QN=nfet(rds_on=5.0, vgs_th=(1, 2.5)), QP=pfet()),
            )
        )
        self.assertEqual(self.kinds(g, 'QN'), [('SW', 'S', 'D', ()), ('D', 'S', 'D', ('body',))])
        self.assertEqual(self.kinds(g, 'QP'), [('SW', 'S', 'D', ()), ('D', 'D', 'S', ('body',))])
        channel = g.elements[0]
        self.assertEqual(
            (channel.pads, channel.value, channel.control),
            (
                ('2', '3'),
                {'ohms': 5.0},
                dict(by='vgs', plus='G', minus='S', sign=1, threshold=[1, 2.5], pads=('1', '2')),
            ),
        )

    def test_elements_of_the_other_kinds(self):
        parts = dict(
            T1=P('npn', {1: 'B', 2: 'E', 3: 'C'}),
            T2=P('pnp', {1: 'B', 2: 'E', 3: 'C'}),
            D1=P('led', {1: 'K', 2: 'A'}),
            D2=P('tvs', {1: 'A', 2: 'K'}),
            C1=P('1uF', {1: 'A', 2: 'K'}),
            R1=P('4k7', {1: 'A', 2: 'K'}),
            FB1=P('600R@100MHz', {1: 'A', 2: 'K'}),
            SW1=P('tact', {1: 'A', 2: 'A', 3: 'K', 4: 'K2'}),
            U1=P('switch ic', {1: 'VIN', 2: 'EN', 3: 'OUT', 4: 'TAP'}),
            J1=P('header', {1: 'A', 2: 'K'}),
        )
        devices = dict(
            T1=bjt(b=1, e=2, c=3),
            T2=bjt('pnp', b=1, e=2, c=3),
            D1=diode(a=2, k=1, style='led', vf=(1.8, 2.2)),
            D2=diode(a=1, k=2, style='tvs', bidirectional=True),
            C1=capacitor(),
            FB1=link(),
            SW1=switch(a=(1, 2), b=(3, 4)),
            U1=ic(
                dict(vin=port(1, 'supply'), en=port(2, 'input', vih=1.2), out=port(3, 'analog'), tap=port(4, 'analog')),
                passes=[dict(a='vin', b='out', control='en', ohms=0.1), dict(a='out', b='tap')],
            ),
            J1=connector((1, 2), rated_a=1),
        )
        g = Graph(netlist(parts, devices, rails={}))
        self.assertEqual(self.kinds(g, 'T1'), [('D', 'B', 'E', ('junction',)), ('SW', 'C', 'E', ())])
        self.assertEqual(self.kinds(g, 'T2'), [('D', 'E', 'B', ('junction',)), ('SW', 'C', 'E', ())])
        self.assertEqual(self.kinds(g, 'D1'), [('D', 'A', 'K', ('led',))])
        self.assertEqual(self.kinds(g, 'D2'), [('D', 'A', 'K', ('tvs', 'bidirectional'))])
        values = {e.ref: e.value for e in g.elements if e.kind in 'RC' and not e.tags}
        self.assertEqual(
            values, dict(C1={'farads': 1e-06}, R1={'ohms': 4700.0}, FB1={'ohms': None})
        )  # values of the parts; a link: unknown
        self.assertEqual(
            self.kinds(g, 'SW1'), [('R', 'K', 'K2', ('internal',)), ('SW', 'A', 'K', ())]
        )  # pads of one role are joined inside
        self.assertEqual(
            self.kinds(g, 'U1'),
            [
                ('PORT', 'VIN', None, ()),
                ('PORT', 'EN', None, ()),
                ('PORT', 'OUT', None, ()),
                ('PORT', 'TAP', None, ()),
                ('SW', 'VIN', 'OUT', ('pass',)),
                ('R', 'OUT', 'TAP', ('pass',)),
            ],
        )
        self.assertEqual(
            next(e.control for e in g.elements if e.ref == 'U1' and e.kind == 'SW'),
            dict(by='level', plus='EN', active='high', pads=('2',)),
        )
        self.assertEqual([e.value for e in g.elements if e.ref == 'J1'], [dict(character='contact', rated_a=1)] * 2)

    def test_unfitted_parts_unbound_pads_series_parts_and_arrays(self):
        n = netlist(
            dict(
                Q1=P('N', {1: 'G', 2: 'GND', 3: None}),
                R1=R('1k', 'A', 'B'),
                R2=P('0R', {1: 'B', 2: 'C'}, populated=False),
                FB1=P('bead', {1: 'C', 2: 'D'}),
                X1=P('unknown', {1: 'A', 2: 'D'}),
                Q2=P('dual', {1: 'S1', 2: 'G1', 3: 'D2', 4: 'S2', 5: 'G2', 6: 'D1'}),
            ),
            dict(Q1=nfet(), Q2=array(nmos(s=1, g=2, d=6), nmos(s=4, g=5, d=3))),
            series=('R1', 'R2', 'FB1'),
        )
        g = Graph(n)
        self.assertEqual([e for e in g.elements if e.ref in ('R2', 'X1')], [])  # unfitted, or no device: no element
        self.assertTrue({'B', 'C'} <= g.nodes)  # the lands of R2 stay on their nets
        self.assertEqual((g.parts['Q1']['pads']['3'], g.private), ('Q1.3', {'Q1.3'}))
        self.assertEqual([(e.a, e.b) for e in g.elements if e.ref == 'Q1'], [('GND', 'Q1.3')] * 2)
        self.assertEqual(
            (g.devices['FB1'].kind, [e.value for e in g.elements if e.ref == 'FB1']), ('link', [{'ohms': None}])
        )
        self.assertEqual((g.logical('A'), g.logical('C'), g.logical('G')), (['A', 'B'], ['C', 'D'], ['G']))
        self.assertEqual(sorted({e.ref for e in g.elements if e.ref.startswith('Q2')}), ['Q2.1', 'Q2.2'])
        self.assertEqual(
            (g.device('Q2.2')[0], g.device('Q2.2')[1].roles['d'], g.device('X1')), ('Q2', ('3',), ('X1', None))
        )
        self.assertEqual(
            g.conducts('D2', 'S2', states={'Q2.2': 'on'})['status'], 'unverified'
        )  # no fitted part: pads claim open
        self.assertEqual(g.conducts('D1', 'S1', states={'Q2.2': 'on'})['status'], 'fail')  # member 1 is not stated
        self.assertEqual(
            steps(g.conducts('D1', 'S1', states={'Q2': 'on'}, only='Q2')), [('Q2.1', 'SW', '6', '1', 'S1')]
        )


class Terminals(unittest.TestCase):
    def test_terminal_gives_pads_node_and_claim(self):
        g = Graph(pulldown())
        self.assertEqual(
            g.terminal('Q1', 'd'),
            dict(
                what='terminal',
                ref='Q1',
                role='d',
                word='drain',
                claim='verified',
                pads=['3'],
                node='OUT',
                net='OUT',
                status='pass',
            ),
        )
        self.assertEqual(g.pin('Q1.g')['node'], 'CTRL')
        self.assertEqual(
            g.pin('Q1.2'),
            dict(what='terminal', ref='Q1', role='2', word='pad', pads=['2'], node='GND', net='GND', status='pass'),
        )
        self.assertEqual(g.terminal('Q1', 'k')['reason'], 'Q1 (nmos) has no role or pad k')
        self.assertEqual(g.terminal('Q9', 'd')['reason'], 'Q9 is not a part of the board')
        gone = Graph(remove('Q1')(pulldown())).terminal('Q1', 'd')
        self.assertEqual((gone['status'], gone['reason']), ('fail', 'Q1 is not fitted'))
        bare = Graph(netlist(dict(D3=P('LED', {1: 'A', 2: 'K'})), {}))
        self.assertEqual(
            [(c['status'], c.get('reason')) for c in (bare.terminal('D3', 'a'), bare.pin('D3.1'))],
            [('unverified', 'D3 has no device model'), ('pass', None)],
        )
        split = Graph(
            netlist(
                dict(Q1=P('N', {1: 'G', 2: 'S', 5: 'D', 6: 'X'}, 'NFET')),
                dict(Q1=nmos(g=1, s=2, d=(5, 6), evidence=ev('NFET'))),
            )
        )
        self.assertEqual(
            (split.terminal('Q1', 'd')['status'], split.terminal('Q1', 'd')['reason']),
            ('fail', 'Q1 drain (pads 5, 6) is on different nets: D, X'),
        )

    def test_on_net_names_the_exchanged_terminal(self):
        g = Graph(pulldown())
        self.assertEqual(
            [g.on_net('Q1', role, net)['status'] for role, net in (('g', 'CTRL'), ('s', 'GND'), ('d', 'OUT'))],
            ['pass'] * 3,
        )
        swapped = Graph(swap_pads('Q1', 2, 3)(pulldown()))
        check = swapped.on_net('Q1', 'd', 'OUT')
        self.assertEqual(
            check,
            dict(
                what='on_net',
                ref='Q1',
                role='d',
                word='drain',
                claim='verified',
                pads=['3'],
                node='GND',
                net='GND',
                expected='OUT',
                found_on_expected='s',
                found_pads=['2'],
                status='fail',
                reason='Q1 drain (pad 3) is on GND, expected OUT; source (pad 2) is on OUT',
            ),
        )
        self.assertEqual(swapped.on_net('Q1', 's', 'GND')['found_on_expected'], 'd')
        self.assertEqual(swapped.on_net('Q1', 'g', 'CTRL')['status'], 'pass')
        open_ = Graph(rewire('Q1.3', None)(pulldown())).on_net('Q1', 'd', 'OUT')
        self.assertEqual(
            (open_['net'], open_['node'], open_['reason']),
            (None, 'Q1.3', 'Q1 drain (pad 3) is not connected, expected OUT'),
        )
        self.assertEqual(g.on_net('R1', '1', '3V3')['status'], 'pass')  # a pad by number needs no claim

    def test_wrong_wiring_fails_whatever_the_evidence_and_right_wiring_is_unverified_without_it(self):
        for mutation, reason in (
            (refit('Q1'), 'Q1: no fitted part declared'),
            (strip_evidence('Q1'), 'Q1: the device model has no evidence'),
            (
                refit('Q1', mpn='OTHER'),
                'Q1: fitted OTHER; evidence is for NFET: re-review pads, electrical, mechanical',
            ),
        ):
            right = Graph(mutation(pulldown())).on_net('Q1', 'd', 'OUT')
            self.assertEqual(
                (right['status'], right['reason'], right['unverified'][0]['claim']), ('unverified', reason, 'pads')
            )
            wrong = Graph(swap_pads('Q1', 2, 3)(mutation(pulldown()))).on_net('Q1', 'd', 'OUT')
            self.assertEqual((wrong['status'], 'unverified' in wrong), ('fail', False))

    def test_an_open_pad_downgrades_only_the_checks_that_use_it(self):
        open_ = ev('IMU-16X').also(
            'IMU-V', source='own datasheet not obtained', reviewed='name', checked=('pads',), open={'pads': (2, 3)}
        )
        imu = ic(
            {name: port(pad, 'input') for name, pad in (('sdo', 2), ('cs', 3), ('scl', 12), ('sda', 13))},
            evidence=open_,
        )
        g = Graph(netlist(dict(U5=P('IMU', {2: 'SDO', 3: 'CS', 12: 'SCL', 13: 'SDA'}, 'IMU-V')), dict(U5=imu)))
        self.assertEqual(
            [g.on_net('U5', role, net)['status'] for role, net in (('scl', 'SCL'), ('sda', 'SDA'), ('sdo', 'SDO'))],
            ['pass', 'pass', 'unverified'],
        )
        self.assertEqual(g.on_net('U5', 'cs', 'CS')['reason'], 'U5 pad 3: pad map open (own datasheet not obtained)')


class Paths(unittest.TestCase):
    def test_a_switch_conducts_only_in_a_stated_state(self):
        g = Graph(pulldown())
        on = g.conducts('OUT', 'GND', states={'Q1': 'on'}, only='Q1')
        self.assertEqual((on['status'], steps(on)), ('pass', [('Q1', 'SW', '3', '2', 'GND')]))
        self.assertEqual(
            g.conducts('OUT', 'GND', states={'Q1': 'off'})['reason'], 'With Q1 off, no path conducts from OUT to GND'
        )
        unstated = g.conducts('OUT', 'GND')  # maybe helps neither primitive
        self.assertEqual(
            (unstated['status'], unstated['reason'], unstated['path'][0]['maybe']),
            ('fail', 'OUT reaches GND only through Q1, whose state is not stated', True),
        )
        blocked = g.blocks('OUT', 'GND')
        self.assertEqual(
            (blocked['status'], blocked['reason']),
            ('fail', 'OUT conducts to GND: Q1 (pad 3 -> 2, GND; state not stated)'),
        )
        self.assertEqual(
            g.blocks('OUT', 'GND', states={'Q1': 'open'})['status'], 'pass'
        )  # open and closed name the same states
        self.assertEqual(
            g.conducts('OUT', 'GND', states={'nmos': 'on'})['status'], 'pass'
        )  # a kind names all its parts
        with self.assertRaises(ValueError):
            g.conducts('OUT', 'GND', states={'Q1': 'high'})

    def test_exchanged_drain_and_source_conduct_through_the_body_diode(self):
        right = Graph(pulldown()).blocks('OUT', 'GND', states={'Q1': 'off'}, through='Q1')
        self.assertEqual(
            right, dict(what='blocks', a='OUT', b='GND', states={'Q1': 'off'}, through=['Q1'], status='pass')
        )
        wrong = Graph(swap_pads('Q1', 2, 3)(pulldown())).blocks('OUT', 'GND', states={'Q1': 'off'}, through='Q1')
        self.assertEqual(
            (wrong['status'], wrong['reason']), ('fail', 'With Q1 off, OUT conducts to GND: Q1 body (pad 2 -> 3, GND)')
        )
        self.assertEqual(
            wrong['path'],
            [dict(ref='Q1', element='D', pad_in='2', pad_out='3', node_out='GND', tags=['body'], maybe=False)],
        )

    def test_p_channel_body_diode_conducts_from_drain_to_source(self):
        g = Graph(
            netlist(
                dict(Q4=P('PFET', {1: 'GATE', 2: 'VIN', 3: 'VOUT'}, 'PFET'), R1=R('100k', 'GATE', 'VIN')),
                dict(Q4=pfet()),
            )
        )
        self.assertEqual(g.conducts('VIN', 'VOUT', states={'Q4': 'on'}, only='Q4')['status'], 'pass')
        self.assertEqual(g.blocks('VIN', 'VOUT', states={'Q4': 'off'})['status'], 'pass')
        back = g.blocks('VOUT', 'VIN', states={'Q4': 'off'})  # the reverse body-diode path
        self.assertEqual((back['status'], steps(back)), ('fail', [('Q4', 'D', '3', '2', 'VIN')]))
        self.assertEqual(g.conducts('VOUT', 'VIN', states={'Q4': 'off'})['path'][0]['tags'], ['body'])
        undirected = g.blocks('VIN', 'VOUT', states={'Q4': 'off'}, directed=False)
        self.assertEqual((undirected['status'], undirected['path'][-1]['node_out']), ('fail', 'VIN'))

    def test_back_to_back_pair_isolates_both_ways_unless_one_is_exchanged(self):
        g, off = Graph(pair()), {'Q2': 'off', 'Q3': 'off'}
        self.assertEqual(
            [g.blocks(a, b, states=off)['status'] for a, b in (('VBUS_A', 'VBUS_B'), ('VBUS_B', 'VBUS_A'))],
            ['pass', 'pass'],
        )
        self.assertEqual(
            g.conducts('VBUS_A', 'VBUS_B', states={'Q2': 'on', 'Q3': 'on'}, only=('Q2', 'Q3'))['status'], 'pass'
        )
        self.assertEqual(
            g.conducts('VBUS_A', 'VBUS_B', states={'Q2': 'on'})['reason'],
            'VBUS_A reaches VBUS_B only through Q3, whose state is not stated',
        )
        wrong = Graph(pair(q3={1: 'CAP_GATE', 2: 'VBUS_B', 3: 'CAP_MID'}))
        ab, ba = wrong.blocks('VBUS_A', 'VBUS_B', states=off), wrong.blocks('VBUS_B', 'VBUS_A', states=off)
        self.assertEqual(
            (ab['status'], describe(ab['path']), ba['status']),
            ('fail', 'Q2 body (pad 3 -> 2, CAP_MID), Q3 body (pad 3 -> 2, VBUS_B)', 'pass'),
        )

    def test_a_path_may_end_at_a_rail_and_never_passes_through_one(self):
        g = Graph(
            netlist(
                dict(R1=R('10k', '3V3', 'A'), R2=R('10k', '3V3', 'B'), R3=R('1k', 'A', 'GND'), R4=R('1k', 'GND', 'B')),
                {},
            )
        )
        self.assertEqual(
            [g.conducts(a, b)['status'] for a, b in (('A', '3V3'), ('3V3', 'B'), ('3V3', 'GND'), ('A', 'B'))],
            ['pass', 'pass', 'pass', 'fail'],
        )
        self.assertEqual(g.blocks('A', 'B')['status'], 'pass')
        self.assertEqual(g.reach('A'), {'A', '3V3', 'GND'})
        floating = Graph(
            netlist(dict(R1=R('10k', '3V3', 'A'), R2=R('10k', '3V3', 'B')), {}, rails={})
        )  # the same net, not a rail
        self.assertEqual((floating.conducts('A', 'B')['status'], floating.reach('A')), ('pass', {'A', '3V3', 'B'}))

    def test_through_only_and_avoid_select_by_reference_or_kind(self):
        g = Graph(
            netlist(
                dict(
                    R1=R('22R', 'A', 'M'),
                    R2=R('22R', 'M', 'B'),
                    R3=R('1k', 'A', 'B'),
                    D1=P('D', {1: 'A', 2: 'B'}, 'DIODE'),
                ),
                dict(D1=diode(a=1, k=2, evidence=ev('DIODE'))),
            )
        )
        self.assertEqual(steps(g.conducts('A', 'B')), [('R3', 'R', '1', '2', 'B')])  # the shortest path
        self.assertEqual([s[0] for s in steps(g.conducts('A', 'B', through=('R1', 'R2')))], ['R1', 'R2'])
        self.assertEqual(g.conducts('A', 'B', through=('R2', 'R1'))['status'], 'fail')  # in this order
        self.assertEqual([s[0] for s in steps(g.conducts('A', 'B', avoid=('R3', 'diode')))], ['R1', 'R2'])
        self.assertEqual([s[0] for s in steps(g.conducts('A', 'B', only='diode'))], ['D1'])
        self.assertEqual(g.conducts('B', 'A', only='D')['status'], 'fail')  # an element kind; against the diode
        self.assertEqual(g.conducts('B', 'A', only='D', directed=False)['status'], 'pass')
        self.assertEqual(g.blocks('A', 'B', avoid=('R1', 'R3', 'D1'))['status'], 'pass')
        self.assertEqual(
            g.blocks('A', 'B', avoid=('R3', 'D1'))['reason'],
            'A conducts to B besides R3, D1: R1 (pad 1 -> 2, M), R2 (pad 1 -> 2, B)',
        )
        self.assertEqual(g.blocks('B', 'A', through='D1')['status'], 'pass')  # other paths do not count

    def test_a_path_under_through_does_not_repeat_a_node(self):
        loop = dict(
            R1=R('1k', 'A', 'B'), R5=R('1k', 'A', 'M'), R6=R('1k', 'M', 'A')
        )  # R5 lies on a loop beside the path
        g = Graph(netlist(loop, {}))
        self.assertEqual(
            (g.conducts('A', 'B', through='R5')['status'], g.blocks('A', 'B', through='R5')['status']), ('fail', 'pass')
        )
        longer = Graph(netlist(dict(loop, R7=R('1k', 'M', 'X'), R8=R('1k', 'X', 'Y'), R9=R('1k', 'Y', 'B')), {}))
        self.assertEqual([s[0] for s in steps(longer.conducts('A', 'B', through='R5'))], ['R5', 'R7', 'R8', 'R9'])
        with mock.patch.object(graph_module, 'SEARCH_LIMIT', 3):
            bounded = longer.conducts('A', 'B', through='R5')
        self.assertEqual(
            (bounded['status'], bounded['reason']), ('unverified', 'path search between A and B exceeded its bound')
        )

    def test_diodes_capacitors_and_breakdown(self):
        g = Graph(
            netlist(
                dict(
                    D1=P('D', {1: 'A', 2: 'K'}, 'DIODE'), C1=P('1uF', {1: 'K', 2: 'B'}), D2=P('TVS', {1: 'A', 2: 'T'})
                ),
                dict(
                    D1=diode(a=1, k=2, style='zener', evidence=ev('DIODE')),
                    C1=capacitor(),
                    D2=diode(a=1, k=2, bidirectional=True),
                ),
            )
        )
        self.assertEqual(
            [g.conducts(a, b)['status'] for a, b in (('A', 'K'), ('K', 'A'), ('A', 'B'), ('A', 'T'))],
            ['pass', 'fail', 'fail', 'fail'],
        )
        self.assertEqual(g.conducts('A', 'B', ac=True)['status'], 'pass')
        self.assertEqual([g.blocks(a, b)['status'] for a, b in (('K', 'A'), ('A', 'T'), ('T', 'A'))], ['pass'] * 3)
        reverse = g.blocks('K', 'A', breakdown=True)
        self.assertEqual((reverse['status'], reverse['path'][0]['tags']), ('fail', ['zener', 'breakdown']))
        self.assertEqual(g.blocks('A', 'T', breakdown=True)['status'], 'fail')

    def test_max_ohm_bounds_the_series_resistance(self):
        g = Graph(
            netlist(
                dict(
                    R1=R('22R', 'A', 'M'), R2=R('33R', 'M', 'B'), R3=R('1k', 'A', 'B'), FB1=P('bead', {1: 'B', 2: 'C'})
                ),
                dict(FB1=link()),
            )
        )
        low = g.conducts('A', 'B', max_ohm=60)
        self.assertEqual(
            (low['status'], low['ohms'], [s[0] for s in steps(low)]), ('pass', 55.0, ['R1', 'R2'])
        )  # not the shortest path
        high = g.conducts('A', 'B', max_ohm=47)
        self.assertEqual(
            (high['status'], high['reason']), ('fail', 'A reaches B through 55 ohm at least, more than 47')
        )
        bead = g.conducts('A', 'C', max_ohm=60)
        self.assertEqual(
            (bead['status'], bead['reason'], bead['unverified']),
            (
                'unverified',
                'FB1: resistance is not known',
                [dict(ref='FB1', reason='FB1: resistance is not known', state='ohms')],
            ),
        )
        self.assertEqual(Graph(set_value('R2', '10k')(g.netlist)).conducts('A', 'B', max_ohm=60)['status'], 'fail')

    def test_conducts_rests_on_the_pad_maps_of_the_parts_on_its_path(self):
        on = dict(states={'Q1': 'on'})
        self.assertEqual(Graph(pulldown()).conducts('OUT', 'GND', **on)['status'], 'pass')
        unknown = Graph(refit('Q1', mpn='OTHER')(pulldown())).conducts('OUT', 'GND', **on)
        self.assertEqual(
            (unknown['status'], unknown['unverified'][0]['ref'], 'path' in unknown), ('unverified', 'Q1', True)
        )
        self.assertEqual(
            Graph(refit('Q1', mpn='OTHER')(pulldown())).conducts('3V3', 'OUT')['status'], 'pass'
        )  # R1 only
        bare = Graph(netlist(dict(R1=R('1k', 'A', 'M'), D3=P('LED', {1: 'M', 2: 'B'})), {}))
        self.assertEqual(bare.conducts('A', 'B')['status'], 'fail')
        named = bare.conducts('A', 'B', through='D3')  # a part the query needs, without a model
        self.assertEqual((named['status'], named['reason']), ('unverified', 'D3 has no device model'))

    def test_blocks_rests_on_the_parts_that_could_join_the_two_sides(self):
        off = dict(states={'Q2': 'off', 'Q3': 'off'})
        base = pair()
        base.parts.update(D9=P('TVS', {1: 'GND', 2: 'VBUS_A'}), U7=P('charger', {1: 'VBUS_A', 2: 'GND', 3: 'STAT'}))
        self.assertEqual(Graph(base).blocks('VBUS_A', 'VBUS_B', **off)['status'], 'pass')  # D9, U7 touch one side only
        stale = Graph(refit('Q3', mpn='OTHER')(base)).blocks(
            'VBUS_A', 'VBUS_B', **off
        )  # A reaches CAP_MID through Q2's body
        self.assertEqual((stale['status'], [u['ref'] for u in stale['unverified']]), ('unverified', ['Q3']))
        self.assertEqual(
            Graph(refit('Q2', mpn='OTHER')(base)).blocks('VBUS_A', 'VBUS_B', **off)['status'], 'pass'
        )  # Q3 alone holds it
        across = base.copy()
        across.parts['U7']['pads']['3'] = 'VBUS_B'
        unmodelled = Graph(across).blocks('VBUS_A', 'VBUS_B', **off)
        self.assertEqual((unmodelled['status'], unmodelled['reason']), ('unverified', 'U7 has no device model'))
        self.assertEqual(Graph(across).blocks('VBUS_A', 'VBUS_B', avoid='U7', **off)['status'], 'pass')
        across.devices['U7'] = ic(dict(a=port(1, 'supply'), g=port(2, 'ground'), b=port(3, 'analog')))
        self.assertEqual(
            Graph(across).blocks('VBUS_A', 'VBUS_B', **off)['status'], 'pass'
        )  # modelled: ports do not pass current
        named = Graph(refit('Q2', mpn='OTHER')(base))
        self.assertEqual(
            (
                named.blocks('VBUS_B', 'VBUS_A', **off)['status'],
                named.blocks('VBUS_B', 'VBUS_A', through='Q3', **off)['status'],
            ),
            ('unverified', 'pass'),
        )  # under through, only Q3 is asked about

    def test_cut_holds_when_every_path_runs_through_the_named_parts(self):
        series = dict(R5=R('33R', 'TX', 'MID'), R6=R('0R', 'MID', 'J'))
        g = Graph(netlist(series, {}))
        check = g.cut('TX', 'J', ('R5',))
        self.assertEqual(
            (check['status'], check['refs'], check['conducts']['status'], check['blocks']['avoid']),
            ('pass', ['R5'], 'pass', ['R5']),
        )
        bypass = Graph(netlist(dict(series, R7=R('0R', 'TX', 'MID')), {})).cut('TX', 'J', 'R5')
        self.assertEqual(
            (bypass['status'], bypass['reason']),
            ('fail', 'TX conducts to J besides R5: R7 (pad 1 -> 2, MID), R6 (pad 1 -> 2, J)'),
        )
        missing = Graph(remove('R5')(g.netlist)).cut('TX', 'J', 'R5')
        self.assertEqual((missing['status'], missing['reason']), ('fail', 'no path conducts from TX to J'))
        bare = Graph(netlist(dict(X5=P('part', {1: 'TX', 2: 'J'})), {})).cut('TX', 'J', 'X5')
        self.assertEqual((bare['status'], bare['reason']), ('unverified', 'X5 has no device model'))
        fet = Graph(netlist(dict(Q4=P('PFET', {1: 'GND', 2: 'VSYS', 3: 'VIN'}, 'PFET')), dict(Q4=pfet()))).cut(
            'VIN', 'VSYS', 'Q4'
        )
        self.assertEqual(
            (fet['status'], fet['conducts']['path'][0]['tags']), ('pass', ['body'])
        )  # reverse-polarity FET: body forward

    def test_unknown_and_equal_endpoints(self):
        g = Graph(pulldown())
        for check in (g.conducts('OUT', 'NOPE'), g.blocks('NOPE', 'OUT'), g.resistance('OUT', 'NOPE')):
            self.assertEqual((check['status'], check['reason']), ('fail', 'NOPE: not a net of the board'))
        self.assertEqual(
            (g.conducts('OUT', 'OUT')['status'], g.blocks('OUT', 'OUT')['reason'], g.resistance('OUT', 'OUT')['ohms']),
            ('pass', 'OUT and OUT are one node', 0.0),
        )
        rows = [dict(status='pass'), dict(status='unverified'), dict(status='fail')]
        self.assertEqual(
            (worst(rows), worst(rows[:2]), worst(rows[:1]), worst([])), ('fail', 'unverified', 'pass', 'pass')
        )
        json.dumps(
            [
                g.conducts('OUT', 'GND'),
                g.blocks('OUT', 'GND'),
                g.cut('3V3', 'OUT', 'R1'),
                g.on_net('Q1', 'd', 'GND'),
                g.resistance('CTRL', 'GND'),
            ]
        )


class Resistance(unittest.TestCase):
    def ohms(self, parts, a, b, **more):
        return Graph(netlist(parts, more.pop('devices', {}), **more)).resistance(a, b)

    def test_series_parallel_and_bridge(self):
        self.assertEqual(
            self.ohms(dict(R1=R('10k', 'A', 'M'), R2=R('22k', 'M', 'B')), 'A', 'B'),
            dict(what='resistance', a='A', b='B', parts=['R1', 'R2'], ohms=32000.0, status='pass'),
        )
        self.assertEqual(
            self.ohms(dict(R1=R('10k', 'A', 'B'), R2=R('10k', 'A', 'B'), R3=R('4k7', 'B', 'X')), 'A', 'B')['ohms'],
            5000.0,
        )
        bridge = dict(
            R1=R('1R', 'A', 'M'), R2=R('2R', 'A', 'N'), R3=R('3R', 'M', 'N'), R4=R('4R', 'M', 'B'), R5=R('5R', 'N', 'B')
        )
        self.assertAlmostEqual(self.ohms(bridge, 'A', 'B')['ohms'], 61 / 21, places=9)

    def test_divider_taps_do_not_meet_through_a_rail(self):
        divider = dict(R1=R('100k', 'VBAT', 'SENSE'), R2=R('100k', 'SENSE', 'GND'), R3=R('10k', 'VBAT', 'GND'))
        rails = {'VBAT': 'supply', 'GND': 'ground'}
        self.assertEqual(
            [self.ohms(divider, a, b, rails=rails)['ohms'] for a, b in (('VBAT', 'SENSE'), ('SENSE', 'GND'))],
            [100000.0, 100000.0],
        )
        self.assertAlmostEqual(self.ohms(divider, 'VBAT', 'SENSE', rails={})['ohms'], 100e3 * 110e3 / 210e3, places=3)

    def test_links_unknown_values_and_missing_connections(self):
        zero = dict(R1=R('10k', 'A', 'M'), R2=R('0R', 'M', 'B'), R3=R('NTC', 'B', 'X'))
        self.assertEqual((self.ohms(zero, 'A', 'B')['ohms'], self.ohms(zero, 'M', 'B')['ohms']), (10000.0, 0.0))
        unknown = self.ohms(zero, 'A', 'X')
        self.assertEqual(
            (unknown['status'], unknown['reason'], 'ohms' in unknown),
            ('unverified', 'R3: resistance is not known', False),
        )
        apart = self.ohms(
            dict(R1=R('10k', 'A', 'M'), C1=P('1uF', {1: 'M', 2: 'B'}), R2=R('1k', 'B', 'X')),
            'A',
            'B',
            devices=dict(C1=capacitor()),
        )
        self.assertEqual((apart['status'], apart['reason']), ('fail', 'no resistor-only connection between A and B'))


class PlugIns(unittest.TestCase):
    def test_a_system_joins_board_graphs_with_mates(self):
        main = netlist(
            dict(R1=R('22R', 'TX', 'J_TX'), J1=P('header', {1: 'J_TX', 2: 'GND'})), dict(J1=connector((1, 2)))
        )
        panel = netlist(dict(J2=P('header', {1: 'RX', 2: 'GND'}), R9=R('10k', 'RX', '3V3')), dict(J2=connector((1, 2))))
        g = Graph()
        g.add(main, 'A/main')
        g.add(panel, 'A/panel')
        self.assertEqual(
            (g.netlists['A/panel'], g.rails['A/panel/GND'], g.parts['A/main/J1']['pads']['1']),
            (panel, 'ground', 'A/main/J_TX'),
        )
        self.assertEqual(g.conducts('A/main/TX', 'A/panel/RX')['status'], 'fail')
        g.insert(Element('ffc.1', 'MATE', 'A/main/J_TX', 'A/panel/RX', ('1', '1'), {}, (), None), 'ffc')
        linked = g.conducts('A/main/TX', 'A/panel/RX', max_ohm=100)
        self.assertEqual(
            (linked['status'], steps(linked)),
            ('pass', [('A/main/R1', 'R', '1', '2', 'A/main/J_TX'), ('ffc.1', 'MATE', '1', '1', 'A/panel/RX')]),
        )
        self.assertEqual(g.blocks('A/main/TX', 'A/panel/RX', avoid='ffc')['status'], 'pass')
        self.assertEqual(g.terminal('A/panel/R9', 'a')['node'], 'A/panel/RX')

    def test_mated_rails_are_one_rail(self):
        main = netlist(
            dict(R1=R('1k', 'SENSE', 'GND'), R2=R('1k', 'OTHER', 'GND'), J1=P('header', {1: 'GND'})),
            dict(J1=connector((1,))),
        )
        panel = netlist(dict(R9=R('10k', 'RX', 'GND'), J2=P('header', {1: 'GND'})), dict(J2=connector((1,))))
        g = Graph()
        g.add(main, 'main')
        g.add(panel, 'panel')
        self.assertEqual(g.conducts('panel/RX', 'main/GND')['status'], 'fail')  # two rails, nothing joins them
        g.insert(Element('gnd', 'MATE', 'main/GND', 'panel/GND', ('1', '1'), {}, (), None))
        self.assertEqual(
            (g.group('main/GND'), g.group('panel/RX')), (frozenset({'main/GND', 'panel/GND'}), frozenset({'panel/RX'}))
        )
        reached = g.conducts('panel/RX', 'main/GND')  # a rail endpoint is the whole joined rail
        self.assertEqual((reached['status'], steps(reached)), ('pass', [('panel/R9', 'R', '1', '2', 'panel/GND')]))
        self.assertEqual(
            g.blocks('main/SENSE', 'panel/RX', directed=False)['status'], 'pass'
        )  # and still no path passes through it
        self.assertEqual(g.blocks('main/GND', 'panel/GND')['reason'], 'main/GND and panel/GND are one node')

    def test_registries_take_each_name_once(self):
        self.assertTrue(
            {
                'resistor',
                'link',
                'capacitor',
                'switch',
                'diode',
                'nmos',
                'pmos',
                'npn',
                'pnp',
                'ic',
                'connector',
                'array',
            }
            <= set(spec.KINDS)
        )
        with self.assertRaises(DesignError):
            spec.kind('nmos', roles=dict(g='gate'))(lambda device, value: [])
        self.assertEqual(
            (
                spec.many(spec.REF).many,
                spec.optional(spec.NET).required,
                spec.one_of('high', 'low').choices,
                spec.RETURN.rail,
                spec.SUPPLY.kind,
            ),
            (True, False, ('high', 'low'), 'ground', 'net'),
        )
        for name, decorator, table in (
            (
                't_contract',
                spec.contract('t_contract', family='test', params=dict(device=spec.REF)),
                spec.CONTRACTS,
            ),
            ('t_method', spec.extension('t_method'), spec.EXTENSIONS),
            ('t_section', spec.report_section('t_section'), spec.REPORT_SECTIONS),
        ):
            self.addCleanup(table.pop, name)
            decorator(len)
        self.assertEqual(
            (
                spec.CONTRACTS['t_contract'].params['device'].kind,
                spec.CONTRACTS['t_contract'].check,
                spec.EXTENSIONS['t_method'],
                spec.REPORT_SECTIONS['t_section'],
            ),
            ('ref', len, len, len),
        )

    def test_findings_run_registered_evaluators_per_variant_and_refresh_after_swaps(self):
        @spec.evaluator('circuit_probe')
        def probe(graph, items):
            return [
                dict(
                    id=item['id'],
                    evidence=dict(variant=graph.netlist.variant, stage=graph.netlist.stage),
                    **{k: check[k] for k in ('status', 'reason') if k in check},
                )
                for item in items
                for check in [graph.on_net(item['ref'], item['role'], item['net'])]
            ]

        self.addCleanup(spec.EVALUATORS.pop, 'circuit_probe')
        from tests.test_circuit_devices import build, compiled

        board = build()
        self.assertEqual(circuit.findings(board), [])  # nothing declared
        board.intent['circuit_probe'] = [
            dict(id='circuit:probe:Q1', ref='Q1', role='d', net='OUT'),
            dict(id='circuit:probe:R1', ref='R1', role='a', net='3V3'),
        ]
        rows = {row['id']: row for row in circuit.findings(board)}
        self.assertEqual(
            {k: r['status'] for k, r in rows.items()}, {'circuit:probe:Q1': 'pass', 'circuit:probe:R1': 'pass'}
        )
        board.assemblies = ['A', 'B']
        board.components['R1'].population = 'A'
        rows = {row['id']: row for row in circuit.findings(board)}
        self.assertEqual(
            (
                rows['circuit:probe:R1']['status'],
                rows['circuit:probe:R1']['evidence']['variant'],
                rows['circuit:probe:Q1']['status'],
            ),
            ('fail', 'B', 'pass'),
        )  # the worst variant counts
        self.assertEqual(
            {row['id']: row['status'] for row in circuit.findings(board, variant='A')}['circuit:probe:R1'], 'pass'
        )
        with tempfile.TemporaryDirectory() as tmp:
            board, data = compiled(tmp)
        probe_q1 = [dict(id='circuit:probe:Q1', ref='Q1', role='d', net='OUT')]
        intent = dict(json.loads(data['intent_json']), circuit_probe=probe_q1, **Netlist.from_board(board).to_intent())
        data['intent_json'] = json.dumps(intent)
        rows = circuit.findings(data)  # from the serialised form alone
        self.assertEqual(
            [(r['id'], r['status'], r['evidence']['stage']) for r in rows], [('circuit:probe:Q1', 'pass', 'compiled')]
        )
        intent['annotation_findings'] = rows + [dict(id='pulled-down:U1.3', status='pass', reason='', evidence={})]
        self.assertFalse(circuit.refresh(intent, data))
        q1 = next(c for c in data['components'] if c['reference'] == 'Q1')
        pads = {data['pads'][i]['number']: i for i in range(q1['first_pad'], q1['first_pad'] + q1['pad_count'])}
        pin_plan.apply(data, {pads['2']: pads['3'], pads['3']: pads['2']})
        self.assertTrue(circuit.refresh(intent, data))
        self.assertEqual(
            [(r['id'], r['status']) for r in intent['annotation_findings']],
            [('circuit:probe:Q1', 'fail'), ('pulled-down:U1.3', 'pass')],
        )
        self.assertEqual(
            (intent['annotation_findings'][0]['evidence']['stage'], intent['annotation_findings'][0]['reason']),
            ('swapped', 'Q1 drain (pad 3) is on GND, expected OUT; source (pad 2) is on OUT'),
        )


if __name__ == '__main__':
    unittest.main()
