# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Operating modes and the DC solver (pcbdc/circuit: modes, solve; docs/circuit/internals.md 7, 13): the solver against
hand-computed circuits on hand-built netlists, then declaration, rows and mutations on the mode fixture."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import At, DesignError
from pcbdc.circuit import (
    Element,
    Graph,
    Netlist,
    bjt,
    diode,
    ic,
    modes,
    nmos,
    pmos,
    port,
    report,
    resistor,
    shift_register,
    switch,
)
from pcbdc.circuit.contracts import BASELINE
from pcbdc.circuit.graph import part
from pcbdc.circuit.solve import solve
from pcbdc.circuit.testing import flips, model, remove, set_value, strip_evidence
from pcbdc.compiler import compile_design
from pcbdc.components import component
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_mode_fixture')
build = FIXTURE.build
MARGIN, CONTENTION, READ = (
    'circuit:mode:clash:margin:U3.in',
    'circuit:mode:clash:contention:MISO',
    'circuit:mode:read:margin:U1.miso',
)
LEVEL, ON, ASSUMED, PULLDOWN = (
    'circuit:mode:reset:level:SRC_EN',
    'circuit:mode:reset:on:Q1',
    'circuit:mode:reset:preconditions',
    'circuit:open-drain-pulldown:Q1',
)
RAILS = {'3V3': [3.3, 0.0], 'GND': [0, 0.0]}
IO = dict(supply='vdd', vih=2.0, vil=0.8, leak_ua=1, voh=(2.9, 0.004), vol=(0.4, 0.004))


def R(value, a, b):
    return part(value, {1: a, 2: b})


def graph(parts, devices=None, rails=RAILS):
    devices = {**{ref: resistor() for ref in parts if ref.startswith('R')}, **(devices or {})}
    return Graph(Netlist('t', parts, rails={net: 'supply' for net in rails}, devices=devices))


def mode(rails=RAILS, ports=None, states=None):
    return dict(name='m', rails=rails, ports=ports or {}, states=states or {})


def chip(**ports):
    """An ic with a supply on pad 1, a ground on pad 2 and the given ports from pad 3 on."""
    return ic(
        dict(
            vdd=port(1, 'supply'),
            gnd=port(2, 'ground'),
            **{name: port(pad, *p[:1], **p[1]) for pad, (name, p) in enumerate(ports.items(), 3)},
        )
    )


def U(*nets):
    return part('ic', {1: '3V3', 2: 'GND', **{pad: net for pad, net in enumerate(nets, 3)}})


def fet(make=nmos, **more):
    return make(g=1, s=2, d=3, **{**dict(vgs_th=(1.0, 2.0), vgs_on=4.5, rds_on=5.0), **more})


class Solver(unittest.TestCase):
    def near(self, span, low, high, places=6):
        self.assertAlmostEqual(span[0], low, places)
        self.assertAlmostEqual(span[1], high, places)

    def test_divider_with_rail_and_resistor_tolerances(self):
        parts = dict(R1=R('10k', '3V3', 'MID'), R2=R('20k', 'MID', 'GND'))
        found = solve(graph(parts), mode(), ['MID'])
        self.near(found['nodes']['MID'], 2.2, 2.2)
        self.near(found['currents']['R1'], 1.1e-4, 1.1e-4)
        self.assertEqual((found['corners'], found['gaps'], found['floating'], found['limits']), (1, [], {}, []))
        found = solve(graph(parts), mode({'3V3': [3.3, 0.05], 'GND': [0, 0]}), ['MID'])
        self.near(found['nodes']['MID'], 2.09, 2.31)
        self.assertEqual(found['corners'], 3)  # nominal and both ends of the rail
        found = solve(graph(parts, dict(R1=resistor(tol=0.01), R2=resistor(tol=0.01))), mode(), ['MID'])
        self.near(found['nodes']['MID'], 3.3 * 19.8 / (10.1 + 19.8), 3.3 * 20.2 / (9.9 + 20.2))
        self.assertEqual(
            (found['corners'], [(m['ref'], m['property'], m['value']) for m in found['limits']]),
            (5, [('R1', 'tol', 0.01), ('R2', 'tol', 0.01)]),
        )
        self.assertEqual(
            [(c['ref'], c['claim'], c['status']) for c in found['claims'] if c['claim'] == 'electrical'],
            [('R1', 'electrical', 'unverified'), ('R2', 'electrical', 'unverified')],
        )  # a tolerance is part data

    def test_bridge_and_zero_ohm(self):
        parts = dict(
            R1=R('1k', '3V3', 'A'),
            R2=R('2k', 'A', 'GND'),
            R3=R('2k', '3V3', 'B'),
            R4=R('1k', 'B', 'GND'),
            R5=R('0R', 'A', 'B'),
            C1=R('1u', 'A', 'GND'),
        )
        found = solve(graph(parts), mode(), ['A'])
        self.near(found['nodes']['A'], 1.65, 1.65)  # the 0 ohm link makes two equal halves
        self.near(found['nodes']['B'], 1.65, 1.65)
        self.near(found['currents']['R5'], 0.825e-3, 0.825e-3, 8)  # from A to B: 2.2 V and 1.1 V behind 667 ohm each
        self.assertNotIn('C1', found['currents'])

    def test_diode_drop_at_both_ends_of_vf(self):
        parts = dict(D1=part('D', {1: '3V3', 2: 'N'}), R1=R('1k', 'N', 'GND'))
        found = solve(graph(parts, dict(D1=diode(a=1, k=2, vf=(0.6, 0.7)))), mode(), ['N'])
        self.near(found['nodes']['N'], 2.6, 2.7, 4)
        self.near(found['currents']['D1'], 2.6e-3, 2.7e-3, 6)
        self.assertEqual((found['states'], found['corners']), ({'D1': ['on']}, 3))
        found = solve(graph(parts, dict(D1=diode(a=2, k=1, vf=(0.6, 0.7)))), mode(), ['N'])  # reversed: blocks
        self.near(found['nodes']['N'], 0, 0)
        self.assertEqual(found['states'], {'D1': ['off']})
        found = solve(graph(parts, dict(D1=diode(a=1, k=2))), mode(), ['N'])
        self.assertEqual(
            (found['nodes'], [g['reason'] for g in found['gaps']]),
            ({}, ['D1 is forward biased and vf is not stated: state vf=(min, max) in its device model']),
        )

    def test_two_diodes_in_series_settle_or_leave_the_node_between_them_undefined(self):
        parts = dict(D1=part('D', {1: 'VIN', 2: 'A'}), D2=part('D', {1: 'A', 2: 'B'}), R1=R('1k', 'B', 'GND'))
        devices = dict(D1=diode(a=1, k=2, vf=1.8), D2=diode(a=1, k=2, vf=1.8))
        found = solve(graph(parts, devices, {'VIN': 0, 'GND': 0}), mode({'VIN': [5, 0], 'GND': [0, 0]}), ['A'])
        self.near(found['nodes']['A'], 3.2, 3.2, 4)
        self.near(found['nodes']['B'], 1.4, 1.4, 4)
        found = solve(graph(parts, devices, {'VIN': 0, 'GND': 0}), mode({'VIN': [3.3, 0], 'GND': [0, 0]}), ['A'])
        self.assertEqual(
            (found['floating'], found['states']), ({'A': ''}, {'D1': ['off'], 'D2': ['off']})
        )  # 3.3 V opens neither

    def test_fet_off_on_and_in_between(self):
        parts = dict(Q1=part('NFET', {1: 'VG', 2: 'GND', 3: 'OUT'}), R1=R('10k', '3V3', 'OUT'))
        for volts, state, out in ((0.5, 'off', 3.3), (4.5, 'on', 3.3 * 5 / 10005)):
            found = solve(graph(parts, dict(Q1=fet()), {**RAILS, 'VG': 0}), mode({**RAILS, 'VG': [volts, 0]}), ['OUT'])
            self.near(found['nodes']['OUT'], out, out)
            self.assertEqual((found['states']['Q1'], found['gaps']), ([state], []))
        found = solve(graph(parts, dict(Q1=fet()), {**RAILS, 'VG': 0}), mode({**RAILS, 'VG': [3.0, 0]}), ['OUT'])
        self.assertEqual((found['nodes'], found['corners'], found['states']['Q1']), ({}, 0, ['between']))
        self.assertEqual(found['gaps'][0]['parts'], ['Q1'])
        self.assertIn(
            'Q1: Vgs 3 V lies between the threshold minimum 1.0 V and vgs_on 4.5 V', found['gaps'][0]['reason']
        )
        found = solve(
            graph(parts, dict(Q1=fet()), {**RAILS, 'VG': 0}),
            mode({**RAILS, 'VG': [3.0, 0]}, states={'Q1': 'on'}),
            ['OUT'],
        )
        self.assertEqual((found['states']['Q1'], found['gaps']), (['on'], []))  # a stated state is not solved
        found = solve(
            graph(parts, dict(Q1=fet(rds_on=None)), {**RAILS, 'VG': 0}), mode({**RAILS, 'VG': [5, 0]}), ['OUT']
        )
        self.assertEqual(
            [g['reason'] for g in found['gaps']],
            ['Q1 conducts and rds_on is not stated: state rds_on= in its device model'],
        )
        found = solve(
            graph(parts, dict(Q1=fet(vgs_on=None)), {**RAILS, 'VG': 0}), mode({**RAILS, 'VG': [5, 0]}), ['OUT']
        )
        self.assertIn(
            "Q1: vgs_on is not stated: state vgs_on= in its device model, or its state with m.state('Q1', ...)",
            found['gaps'][0]['reason'],
        )

    def test_resistance_with_switches_as_solved(self):
        parts = dict(Q1=part('NFET', {1: 'VG', 2: 'GND', 3: 'SW'}), R1=R('56k', 'SET', 'GND'), R2=R('20k', 'SET', 'SW'))
        devices = dict(Q1=fet(rds_on=0.05), R1=resistor(tol=0.01), R2=resistor(tol=0.01))
        check = lambda volts, **bounds: modes._resistance(
            graph(parts, devices, {**RAILS, 'VG': 0}),
            mode({**RAILS, 'VG': [volts, 0]}),
            dict(node='SET', min_ohm=bounds.get('low'), max_ohm=bounds.get('high')),
        )[0]
        off = check(0.0, low=55e3, high=57e3)
        self.assertEqual(off['status'], 'unverified')  # only the claims: these bare parts declare no fitted part
        self.assertNotIn('sees', off['reason'])
        self.near(off['ohms'], 56e3 * 0.99, 56e3 * 1.01)
        on = check(5.0, high=15e3)
        both = 1 / (1 / 56e3 + 1 / (20e3 + 0.05))
        self.near(on['ohms'], both * 0.99, both * 1.01, places=0)
        self.assertEqual(check(5.0, low=20e3)['status'], 'fail')
        self.assertIn('lies between the threshold', check(3.0, high=15e3)['reason'])  # not solved: unverified

    def test_p_channel_switch_and_body_diode(self):
        parts = dict(Q1=part('PFET', {1: 'GND', 2: '3V3', 3: 'OUT'}), R1=R('1k', 'OUT', 'GND'))
        found = solve(graph(parts, dict(Q1=fet(pmos, vgs_on=2.5, rds_on=0.1))), mode(), ['OUT'])
        self.near(found['nodes']['OUT'], 3.3 * 1000 / 1000.1, 3.3 * 1000 / 1000.1)
        self.assertEqual(found['states'], {'Q1': ['on'], 'Q1 body': ['off']})
        parts = dict(
            Q1=part('NFET', {1: 'GND', 2: '3V3', 3: 'OUT'}), R1=R('1k', 'OUT', 'GND')
        )  # off; the body diode feeds the drain
        found = solve(graph(parts, dict(Q1=fet(body_vf=(0.5, 0.9)))), mode(), ['OUT'])
        self.near(found['nodes']['OUT'], 2.4, 2.8, 4)
        self.assertEqual(found['states'], {'Q1': ['off'], 'Q1 body': ['on']})
        found = solve(graph(parts, dict(Q1=fet())), mode(), ['OUT'])
        self.assertIn('Q1 is forward biased and body_vf is not stated', found['gaps'][0]['reason'])

    def test_bjt_saturated_or_not(self):
        parts = dict(Q1=part('NPN', {1: 'B', 2: 'C', 3: 'GND'}), R1=R('10k', '3V3', 'B'), R2=R('1k', '3V3', 'C'))
        device = bjt(b=1, c=2, e=3, vbe=0.7, hfe_min=100, vce_sat=0.2)
        found = solve(graph(parts, dict(Q1=device)), mode(), ['C'])
        self.near(found['nodes']['C'], 0.2, 0.2, 4)
        self.near(found['nodes']['B'], 0.7, 0.7, 4)
        self.assertEqual(found['states'], {'Q1 junction': ['on'], 'Q1': ['on']})
        found = solve(graph({**parts, 'R1': R('1M', '3V3', 'B')}, dict(Q1=device)), mode(), ['C'])
        self.assertEqual(found['nodes'], {})
        self.assertIn(
            'Q1 is not saturated: collector 3.1 mA against base 0.0026 mA times hfe_min 100', found['gaps'][0]['reason']
        )
        found = solve(graph({**parts, 'R1': R('10k', 'GND', 'B')}, dict(Q1=device)), mode(), ['C'])
        self.near(found['nodes']['C'], 3.3, 3.3)
        self.assertEqual(found['states'], {'Q1 junction': ['off'], 'Q1': ['off']})

    def test_driver_behind_the_resistance_of_its_limits(self):
        parts = dict(U1=U('OUT'), R1=R('900R', 'OUT', 'GND'), R2=R('900R', 'OUT', '3V3'))
        devices = dict(U1=chip(out=('push_pull', IO)))
        found = solve(graph(parts, devices), mode(ports={'U1.out': 'high'}), ['OUT'])  # (3.3 - 2.9) / 4 mA = 100 ohm
        self.near(found['nodes']['OUT'], 3.3 * 900 / 990, 3.3 * 900 / 990)  # 100 || 900 = 90 ohm above 900
        self.near(found['currents']['U1.out'], 3.0 / 900 - 0.3 / 900, 3.0 / 900 - 0.3 / 900)  # what the port sources
        found = solve(graph(parts, devices), mode(ports={'U1.out': 'low'}), ['OUT'])  # 0.4 / 4 mA = 100 ohm
        self.near(found['nodes']['OUT'], 0.3, 0.3)
        self.assertEqual(found['ports']['U1.out']['state'], 'low')
        self.assertEqual([(m['of'], m['property']) for m in found['limits']], [('U1.out', 'vol')])
        found = solve(graph(parts, dict(U1=chip(out=('open_drain', IO)))), mode(ports={'U1.out': 'high'}), ['OUT'])
        self.near(found['nodes']['OUT'], 1.65 - 450e-6, 1.65 + 450e-6)  # released: 1 uA into 450 ohm

    def test_leakage_dominated_node_and_internal_pull(self):
        parts = dict(U1=U('IN'), R1=R('1M', 'IN', 'GND'))
        found = solve(graph(parts, dict(U1=chip(**{'in': ('input', IO)}))), mode(), ['IN'])
        self.near(found['nodes']['IN'], -1.0, 1.0)  # 1 uA of either sign into 1 Mohm
        self.assertEqual(found['corners'], 3)
        pulled = chip(**{'in': ('input', dict(IO, pull=('up', 1e6)))})
        found = solve(graph(parts, dict(U1=pulled)), mode(), ['IN'])
        self.near(found['nodes']['IN'], 1.65 - 0.5, 1.65 + 0.5)
        found = solve(
            graph(dict(U1=U('IN'), U2=U('IN'), R1=R('1M', 'IN', 'GND')), dict(U1=pulled, U2=pulled)), mode(), ['IN']
        )
        self.assertEqual(found['corners'], 3)  # the leakages at one node are one quantity

    def test_floating_node_and_floating_gate(self):
        device = chip(**{'in': ('input', IO)})
        found = solve(graph(dict(U1=U('IN')), dict(U1=device)), mode(), ['IN'])
        self.assertEqual((found['floating'], sorted(found['nodes']), found['gaps']), ({'IN': ''}, ['3V3', 'GND'], []))
        parts = dict(U1=U('G'), Q1=part('NFET', {1: 'G', 2: 'GND', 3: 'OUT'}), R1=R('10k', '3V3', 'OUT'))
        found = solve(graph(parts, dict(U1=device, Q1=fet())), mode(), ['OUT'])
        self.assertEqual(found['floating'], {'G': ' (it controls Q1)'})
        found = solve(graph({**parts, 'C1': R('100n', 'G', 'GND')}, dict(U1=device, Q1=fet())), mode(), ['OUT'])
        self.assertEqual(found['floating'], {'G': ' (it controls Q1)'})  # a capacitor holds nothing at DC

    def test_switches_stated_default_and_internal(self):
        parts = dict(S1=part('SW', {1: '3V3', 2: 'N'}), R1=R('1k', 'N', 'GND'))
        found = solve(graph(parts, dict(S1=switch())), mode(), ['N'])  # open by default
        self.near(found['nodes']['N'], 0, 0)
        found = solve(graph(parts, dict(S1=switch())), mode(states={'S1': 'on'}), ['N'])
        self.near(found['nodes']['N'], 3.3, 3.3, 5)
        load = ic(
            dict(vin=port(1, 'supply'), out=port(2, 'analog', leak_ua=0), en=port(3, 'input', leak_ua=0)),
            passes=[dict(a='vin', b='out', control='en', ohms=0.1)],
        )
        parts = dict(U1=part('LS', {1: '3V3', 2: 'N', 3: 'GND'}), R1=R('1k', 'N', 'GND'))
        found = solve(graph(parts, dict(U1=load)), mode(), ['N'])
        self.assertEqual(
            [g['reason'] for g in found['gaps']],
            ["U1: the state of its internal switch is not solved: state it with m.state('U1', 'on' or 'off')"],
        )
        found = solve(graph(parts, dict(U1=load)), mode(states={'U1': 'on'}), ['N'])
        self.near(found['nodes']['N'], 3.3 * 1000 / 1000.1, 3.3 * 1000 / 1000.1)

    def test_what_cannot_be_modelled_is_a_gap_with_a_remedy(self):
        def reasons(parts, devices, m=None, rails=RAILS):
            found = solve(graph(parts, devices, rails), m or mode(), ['N'])
            self.assertEqual(found['corners'], 0)
            return [g['reason'] for g in found['gaps']]

        parts = dict(U1=U('N'), R1=R('1k', 'N', 'GND'))
        out = lambda **limits: dict(U1=chip(out=('push_pull', limits)))
        self.assertEqual(
            reasons(parts, out(**IO)),
            [
                "U1.out is a push_pull port whose state mode m does not give: state m.drive('U1.out', 'high' or 'low') or m.release('U1.out')"
            ],
        )
        self.assertEqual(
            reasons(parts, out(supply='vdd'), mode(ports={'U1.out': 'high'})),
            ['U1.out: voh is not stated: state voh=(volts, at amps) in port(...) of the device model of U1'],
        )
        self.assertEqual(
            reasons(parts, out(supply='vdd'), mode(ports={'U1.out': 'released'})),
            ['U1.out: leak_ua is not stated: state leak_ua=microamps in port(...) of the device model of U1'],
        )
        self.assertEqual(
            reasons(parts, out(**IO), mode({'GND': [0, 0]}, ports={'U1.out': 'high'})),
            ["U1.out: driving high needs the voltage of its supply port, which is on 3V3: state m.rail('3V3', volts)"],
        )
        self.assertEqual(
            reasons(dict(R1=R('1k', 'N', 'GND'), R2=R('1k', 'N', '3V3')), {}, mode({'GND': [0, 0]})),
            ["rail 3V3 has no voltage in mode m: state it with m.rail('3V3', volts)"],
        )
        self.assertEqual(
            reasons(parts, dict(U1=chip(**{'in': ('input', IO)})), mode(ports={'U1.in': 'low'})),
            ['U1.in is an input port and cannot be driven low: release it'],
        )
        self.assertEqual(
            reasons(dict(L1=part('FB', {1: '3V3', 2: 'N'}), R1=R('1k', 'N', 'GND')), dict(L1=circuit.link())),
            ['L1: resistance is not known'],
        )
        found = solve(graph(dict(X1=part('?', {1: 'N', 2: 'GND'}), R1=R('1k', 'N', '3V3'))), mode(), ['N'])
        self.assertEqual(
            [c['reason'] for c in found['claims'] if c['status'] != 'verified'], ['X1 has no device model']
        )
        lands = lambda tp: dict(
            TP1=part('TP', tp), MH1=part('MH', {1: 'GND', 2: 'GND'}), R1=R('1k', 'N', 'GND'), R2=R('1k', 'N', '3V3')
        )
        for tp, unmodelled in (
            ({1: 'N'}, []),
            ({1: 'N', 2: 'X'}, ['TP1 has no device model']),
        ):  # one pad, or all on one node, cannot conduct
            found = solve(graph(lands(tp)), mode(), ['N'])
            self.assertEqual([c['reason'] for c in found['claims'] if c['status'] != 'verified'], unmodelled)
        found = solve(graph(parts, out(**IO)), mode(ports={'U1.out': 'high', 'U1.nope': 'low', 'U9.x': 'low'}), ['N'])
        self.assertEqual(
            [(c['status'], c['reason']) for c in found['problems']],
            [('fail', 'U1 (ic) has no role or pad nope'), ('fail', 'U9 is not a part of the board')],
        )

    def test_a_shift_register_output_drives_with_the_limits_of_its_port(self):
        parts = dict(U1=part('sr', {1: '3V3', 2: 'GND', 3: 'N', 4: 'GND'}), R1=R('1k', 'N', 'GND'))
        found = [
            solve(
                graph(parts, dict(U1=shift_register(dict(A=4), q=q, vcc=1, gnd=2))), mode(ports={'U1.q': 'high'}), ['N']
            )
            for q in (port(3, 'push_pull', **dict(IO, supply='vcc')), 3)
        ]
        self.near(found[0]['nodes']['N'], 3.0, 3.0)  # 2.9 V at 4 mA: 100 ohm behind 3.3 V
        self.assertEqual(
            [g['reason'] for g in found[1]['gaps']],
            ['U1.q: voh is not stated: state voh=(volts, at amps) in port(...) of the device model of U1'],
        )
        with self.assertRaisesRegex(DesignError, r'each pin a pad or a port\(\.\.\.\)'):
            shift_register(dict(A=4), q=dict(pad=3))

    def test_corners_are_bounded(self):
        parts = {f'R{k}': R('1k', f'N{k}', f'N{k + 1}') for k in range(13)}
        devices = {ref: resistor(tol=0.01) for ref in parts}
        found = solve(
            graph({**parts, 'RA': R('1k', '3V3', 'N0'), 'RB': R('1k', 'N13', 'GND')}, devices), mode(), ['N5']
        )
        self.assertEqual((found['corners'], found['nodes']), (0, {}))
        self.assertIn('13 quantities with a spread reach N5: more than 12', found['gaps'][0]['reason'])
        del parts['R12']
        found = solve(
            graph({**parts, 'RA': R('1k', '3V3', 'N0'), 'RB': R('1k', 'N12', 'GND')}, devices), mode(), ['N0']
        )
        self.assertEqual(found['corners'], 1 + 2**12)
        self.near(
            found['nodes']['N0'], 3.3 * (1 + 12 * 0.99) / (2 + 12 * 0.99), 3.3 * (1 + 12 * 1.01) / (2 + 12 * 1.01)
        )

    def test_the_cut_stops_at_rails_and_takes_parts_between_rails_by_name(self):
        parts = dict(
            R1=R('1k', '3V3', 'A'),
            R2=R('1k', 'A', 'GND'),
            R3=R('1k', '3V3', 'B'),
            R4=R('1k', 'B', 'GND'),
            R5=R('330R', '3V3', 'GND'),
        )
        found = solve(graph(parts), mode(), ['A'])
        self.assertEqual((sorted(found['nodes']), sorted(found['currents'])), (['3V3', 'A', 'GND'], ['R1', 'R2']))
        found = solve(graph(parts), mode(), refs=['R5'])
        self.near(found['currents']['R5'], 0.01, 0.01)


class Scope:
    """What a system offers to host modes without a Board: names as its joined graph has them, and a list of items."""

    def __init__(self):
        self.items, self.rails = [], {}

    ref = pin = net = staticmethod(str)

    def rail(self, net, kind):
        self.rails[net] = kind

    def declare(self, key, id, cls, text, **item):
        self.items.append(dict(id=id, **item))
        return id


class Joined(unittest.TestCase):
    def test_modes_on_a_joined_graph_declared_without_a_board(self):
        driver = Netlist(
            'main',
            dict(U1=U('TX'), J1=part('J', {1: 'TX'})),
            rails={'3V3': 'supply', 'GND': 'ground'},
            devices=dict(U1=chip(tx=('push_pull', IO))),
        )
        receiver = Netlist(
            'panel',
            dict(U1=U('RX'), J1=part('J', {1: 'RX'}), R1=R('10k', 'RX', 'GND')),
            rails={'3V3': 'supply', 'GND': 'ground'},
            devices=dict(U1=chip(rx=('input', IO)), R1=resistor()),
        )
        joined, scope = Graph(), Scope()
        joined.add(driver, 'a')
        joined.add(receiver, 'b')
        m = modes.mode(scope, 'link', reason='a talks to b')
        for path in 'ab':
            m.rail(f'{path}/3V3', 3.3).rail(f'{path}/GND', 0)
        m.drive('a/U1.tx', 'high')
        row_id = m.expect.margin('b/U1.rx', high=0.4)
        self.assertEqual(
            (row_id, scope.rails['a/3V3'], scope.rails['b/GND']),
            ('circuit:mode:link:margin:b/U1.rx', 'supply', 'ground'),
        )
        items = json.loads(json.dumps(scope.items))
        before = modes.evaluate(joined, items)[0]
        self.assertEqual(
            (before['status'], before['reason']),
            ('fail', 'b/RX is -0.01 V at worst at b/U1.rx: -2.01 V above VIH 2 V, needs 0.4 V.'),
        )
        joined.insert(Element('dock:1', 'MATE', 'a/TX', 'b/RX', ('1', '1'), {}, (), None), 'dock')
        after = modes.evaluate(joined, items)[0]
        self.assertEqual(
            modes.evaluate(joined, [dict(items[0], expect='ripple')])[0]['reason'],
            'Mode expectation ripple is not known to this PCBDC.',
        )
        self.assertEqual(
            (after['status'], after['evidence']['checks'][0]['margins'], sorted(after['evidence']['instances'])),
            ('unverified', {'high': round(3.3 * 10000 / 10100 - 1e-4 - 2.0, 6)}, ['a', 'b']),
        )  # no evidence in this netlist
        self.assertEqual(
            after['evidence']['checks'][0]['solved']['milliamps']['dock:1'],
            [round(3.3 / 10.1 - 1e-3 / 1.01, 6), round(3.3 / 10.1 + 1e-3 / 1.01, 6)],
        )  # the receiver's leakage divides


class Fixture(unittest.TestCase):
    def test_source_is_the_declaring_line(self):
        # Edge times and readings are declared through further code of modes.py; the source still names the board.
        for name, expects in (
            ('circuit_timing_fixture', {'rise', 'settles'}),
            ('circuit_option_fixture', {'points', 'crossings'}),
        ):
            module = PROJECT.module(name)
            lines = Path(module.__file__).read_text().splitlines()
            items = [i for i in module.build().intent['circuit_modes'] if i['expect'] in expects]
            self.assertEqual({i['expect'] for i in items}, expects)
            for item in items:
                file, line = item['source'].split(':')
                self.assertEqual(file, name + '.py')
                self.assertIn(f'.expect.{item["expect"]}(', lines[int(line) - 1])

    def rows(self, mutation=None):
        board = build()
        netlist = board.circuit.netlist()
        return {row['id']: row for row in circuit.evaluate(mutation(netlist) if mutation else netlist, board.intent)}

    def test_declaration(self):
        board = build()
        items = {item['id']: item for item in board.intent['circuit_modes']}
        self.assertEqual(
            list(items),
            [
                'circuit:mode:lit:current:D_PWR',
                'circuit:mode:lit:current:D_RUN',
                MARGIN,
                CONTENTION,
                READ,
                LEVEL,
                ON,
                ASSUMED,
            ],
        )
        self.assertEqual(
            items[LEVEL],
            dict(
                id=LEVEL,
                expect='level',
                params=dict(node='SRC_EN', above=None, below='vil', of='U4.in'),
                source=items[LEVEL]['source'],
                mode=dict(
                    name='reset',
                    reason='processor in reset, pins released',
                    rails={'3V3': [3.3, 0.05], 'GND': [0, 0.0]},
                    ports={'U1.grant': 'released'},
                    states={},
                    assumptions=[['firmware', 'the grant pin is not driven before the controller reports attach']],
                ),
            ),
        )
        self.assertRegex(items[LEVEL]['source'], r'^circuit_mode_fixture\.py:\d+$')
        self.assertEqual(
            items['circuit:mode:lit:current:D_RUN']['mode']['rails'], {'3V3': [3.3, 0.05], 'GND': [0, 0.0]}
        )  # a component's terminals
        requirements = {r['id']: r for r in board.intent['requirements']}
        self.assertEqual(
            [(requirements[i]['cls'], requirements[i]['check']) for i in (LEVEL, ASSUMED)],
            [('hard', 'netlist'), ('unknown', 'netlist')],
        )
        self.assertEqual(requirements[LEVEL]['text'], 'Mode reset: SRC_EN level below vil of U4.in')
        m = board.circuit.mode('more')
        for wrong in (
            lambda: m.drive('U1.miso', 'up'),
            lambda: m.state('Q1', 'half'),
            lambda: m.expect.level('SRC_EN'),
            lambda: m.expect.level('SRC_EN', above='vih'),
            lambda: m.expect.margin('U1.miso'),
            lambda: m.expect.current('R1'),
            lambda: m.rail('NOPE', 1),
            lambda: m.release('U9.x'),
            lambda: board.circuit.mode('reset').expect.on('Q1'),
        ):
            self.assertRaises(DesignError, wrong)
        self.assertEqual(
            (m.state('Q1', 'closed').data['states'], m.expect.off('Q1', id='circuit:mode:more:q1', cls='soft')),
            ({'Q1': 'on'}, 'circuit:mode:more:q1'),
        )

    def test_preconditions_of_a_component_mode_carry_the_instance(self):
        @component('assumed', terminals=dict(vcc='supply', gnd='ground'))
        def assumed(c):
            c.add('R', FIXTURE.R('680R')).pins(**{'1': c.nets.vcc, '2': c.nets.gnd})
            c.circuit.mode('lit').assume('sequencing', 'supply up before use')

        board = build()
        for i, name in enumerate(('A', 'B')):
            board.integrate(
                assumed(), name, connect=dict(vcc='3V3', gnd='GND'), where=At(60 + 9 * i, 30), module='fixture'
            )
        self.assertEqual(
            sorted(r['id'] for r in board.circuit_report() if 'preconditions' in r['id']),
            ['circuit:mode:lit:preconditions:A', 'circuit:mode:lit:preconditions:B', ASSUMED],
        )

    def test_rows_and_evidence(self):
        found = self.rows()
        self.assertEqual(
            {key: row['status'] for key, row in found.items()},
            {
                PULLDOWN: 'pass',
                'circuit:mode:lit:current:D_PWR': 'pass',
                'circuit:mode:lit:current:D_RUN': 'pass',
                MARGIN: 'pass',
                CONTENTION: 'pass',
                READ: 'pass',
                LEVEL: 'pass',
                ON: 'pass',
                ASSUMED: 'unverified',
                BASELINE: 'pass',
            },
        )
        self.assertEqual(
            found[ASSUMED]['reason'],
            'Mode reset rests on preconditions the hardware cannot show: firmware: the grant pin is not driven before '
            'the controller reports attach.',
        )
        self.assertEqual(
            found[CONTENTION]['reason'],
            'U1.miso (low) and U2.q (high) drive against each other with up to 1.505 mA; meanwhile U3.in sees 0.084..0.094 V',
        )
        evidence = found[MARGIN]['evidence']
        check = evidence['checks'][0]
        high = 3.465 / (100 + 2200 * 0.99 + 100)  # the largest current: high rail, small resistor
        self.assertEqual(
            (
                evidence['mode'],
                evidence['expectation'],
                evidence['conditions']['ports'],
                evidence['expected'],
                evidence['netlist']['stage'],
            ),
            ('clash', 'margin', {'U2.q': 'high', 'U1.miso': 'low'}, dict(pin='U3.in', low=0.2, high=0.4), 'source'),
        )
        self.assertEqual(
            (
                check['what'],
                check['node'],
                check['status'],
                check['solved']['corners'],
                check['solved']['states'],
                check['solved']['ports'],
            ),
            ('margin', 'MISO', 'pass', 9, {}, {'U1.miso': 'low', 'U3.in': 'released', 'U2.q': 'high'}),
        )  # nominal, and the ends of rail, R1 and leakage
        self.assertAlmostEqual(check['solved']['volts']['MISO'][1], high * 100 + 1e-6 * 100, 5)
        self.assertAlmostEqual(
            check['margins']['low'], 0.3 * 3.135 - (3.135 / (100 + 2178 + 100) * 100 + 1e-4), 5
        )  # per corner: VIL is a share of the supply there
        self.assertAlmostEqual(check['solved']['milliamps']['R1'][1], high * 1e3, 3)
        self.assertEqual(
            [(m['of'], m['property'], m['value']) for m in check['limits']],
            [
                ('R1', 'tol', 0.01),
                ('U1.miso', 'vol', [0.4, 0.004]),
                ('U2.q', 'voh', [2.9, 0.004]),
                ('U3.in', 'leak_ua', 1),
                ('U3.in', 'vil', '0.3*vdd'),
                ('U3.in', 'vih', '0.7*vdd'),
            ],
        )
        self.assertEqual(
            (
                sorted(evidence['devices']),
                evidence['devices']['U2']['model']['source'],
                evidence['devices']['U2']['claims']['electrical'],
            ),
            (['R1', 'U1', 'U2', 'U3'], 'datasheet: pinning and limits', 'verified'),
        )
        level = found[LEVEL]['evidence']['checks'][0]
        self.assertEqual(
            (level['value'], level['solved']['states'], sorted(level['solved']['volts'])),
            ('0.001..0.001 V', {'Q1': ['on'], 'Q1 body': ['off']}, ['3V3', 'GND', 'HOLD', 'SRC_EN']),
        )
        self.assertAlmostEqual(
            level['solved']['volts']['HOLD'][0], 3.135 - 0.1, 5
        )  # 1 uA into the 100 k bias, at the low rail
        self.assertEqual(
            found['circuit:mode:lit:current:D_PWR']['reason'], 'D_PWR carries 1.375..2.449 mA'
        )  # (3.135 - 2.2) / 680, (3.465 - 1.8) / 680

    def test_zero_ohm_fails_contention_and_receiver_level_with_the_same_connectivity(self):
        self.assertEqual(
            flips(
                self,
                build,
                set_value('R1', '0R'),
                CONTENTION,
                to='fail',
                also=(MARGIN, READ),
                says=(
                    'MISO carries contention: U1.miso (low) and U2.q (high) drive against each other with up to 27.632 mA, limit 4 mA',
                    'meanwhile U3.in sees',
                ),
            ),
            [0],
        )
        flips(
            self,
            build,
            set_value('R1', '0R'),
            MARGIN,
            to='fail',
            also=(CONTENTION, READ),
            says=(
                'MISO is 1.733 V at worst at U3.in',
                '-0.693 V below VIL 1.039 V, needs 0.2 V',
                '-0.693 V above VIH 2.425 V, needs 0.4 V',
            ),
        )
        self.assertEqual(self.rows(set_value('R1', '0R'))[READ]['status'], 'pass')
        flips(
            self,
            build,
            model(
                'U2',
                ic(
                    dict(
                        vdd=port(1, 'supply'),
                        gnd=port(2, 'ground'),
                        q=port(3, 'push_pull', **dict(FIXTURE.DRIVE, i_max=0.001)),
                    ),
                    evidence=FIXTURE.EV['SR-1'],
                ),
            ),
            CONTENTION,
            to='fail',
            says=('MISO loads U2.q with up to 1.504 mA, its i_max is 1 mA',),
        )
        weakest = model(
            'U2',
            ic(
                dict(
                    vdd=port(1, 'supply'),
                    gnd=port(2, 'ground'),
                    q=port(3, 'push_pull', supply='vdd', voh=(2.9, 0.004), vol=(0.4, 0.004)),
                ),
                evidence=FIXTURE.EV['SR-1'],
            ),
        )  # no i_short: the current is a lower bound
        flips(
            self,
            build,
            weakest,
            CONTENTION,
            to='unverified',
            also=(BASELINE,),
            says=(
                'U2.q: the contention current on MISO is a lower bound (1.481 mA with U2.q at its weakest, from voh): state i_short=',
            ),
        )
        short = self.rows(lambda netlist: set_value('R1', '0R')(weakest(netlist)))[
            CONTENTION
        ]  # even the lower bound is over the limit
        self.assertEqual(short['status'], 'fail')
        self.assertIn('drive against each other with at least up to', short['reason'])

    def test_removed_bias_resistor_fails_the_level_while_the_contract_passes(self):
        self.assertEqual(
            flips(
                self,
                build,
                remove('R3'),
                LEVEL,
                to='fail',
                also=(ON,),
                says=(
                    'HOLD floats (it controls Q1): nothing but leakage holds it, no resistive path to a rail or a driver',
                ),
            ),
            [0],
        )
        after = self.rows(remove('R3'))
        self.assertEqual((after[PULLDOWN]['status'], after[ON]['status']), ('pass', 'fail'))
        flips(self, build, remove('R2'), LEVEL, to='pass', also=())  # the enable is still held low
        flips(self, build, remove('Q1'), ON, to='fail', says=('Q1 is not fitted',), also=(LEVEL, PULLDOWN))
        self.assertIn(
            'SRC_EN is 3.475 V at worst, not below VIL 1.039 V of U4.in', self.rows(remove('Q1'))[LEVEL]['reason']
        )
        flips(
            self,
            build,
            remove('R1'),
            READ,
            to='fail',
            says=('MISO floats: nothing but leakage',),
            also=(MARGIN, CONTENTION),
        )

    def test_unverified_between_thresholds_missing_limit_and_evidence(self):
        slow = FIXTURE.NFET.device.props | dict(vgs_on=4.5)
        device = lambda **props: nmos(
            g=1,
            s=2,
            d=3,
            evidence=FIXTURE.EV['NFET-2'],
            **{k: tuple(v) if isinstance(v, list) else v for k, v in props.items()},
        )
        flips(
            self,
            build,
            model('Q1', device(**slow)),
            LEVEL,
            to='unverified',
            also=(ON,),
            says=('Q1: Vgs 3.3 V lies between the threshold minimum 0.8 V and vgs_on 4.5 V', 'Raise the gate drive'),
        )
        self.assertEqual(
            self.rows(model('Q1', device(**slow)))[LEVEL]['evidence']['checks'][0]['solved']['states']['Q1'],
            ['between'],
        )
        receiver = lambda **limits: ic(
            dict(vdd=port(1, 'supply'), gnd=port(2, 'ground'), **{'in': port(3, 'input', supply='vdd', **limits)}),
            evidence=FIXTURE.EV['RX-1'],
        )
        flips(
            self,
            build,
            model('U4', receiver(vih=2.0, leak_ua=1)),
            LEVEL,
            to='unverified',
            also=(BASELINE,),
            says=(
                "U4.in: vil is not stated: state vil= (volts, or a share of the supply as '0.7*vdd') in port(...) of the device model of U4",
            ),
        )
        flips(
            self,
            build,
            model('U4', receiver(vil=0.8)),
            LEVEL,
            to='unverified',
            also=(ON, BASELINE),
            says=('U4.in: leak_ua is not stated: state leak_ua=microamps in port(...) of the device model of U4',),
        )
        flips(
            self,
            build,
            strip_evidence('Q1', 'electrical'),
            LEVEL,
            to='unverified',
            says=('Q1: electrical not checked for NFET-2',),
            also=(ON, BASELINE),
        )
        flips(
            self,
            build,
            strip_evidence('U1', 'electrical'),
            READ,
            to='unverified',
            says=('U1: electrical not checked for MCU-1',),
            also=(MARGIN, CONTENTION, LEVEL, ON, BASELINE),
        )
        flips(
            self,
            build,
            strip_evidence('R1'),
            CONTENTION,
            to='unverified',
            says=('R1: the device model has no evidence',),
            also=(MARGIN, READ, BASELINE),
        )
        flips(
            self,
            build,
            model('U3'),
            READ,
            to='unverified',
            says=("U3 has no device model: declare board.device('U3', ...)",),
            also=(MARGIN, CONTENTION, BASELINE),
        )
        flips(
            self,
            build,
            set_value('R_PWR', '10R'),
            'circuit:mode:lit:current:D_PWR',
            to='fail',
            says=('D_PWR carries up to 166.483 mA, limit 5 mA',),
        )
        flips(
            self,
            build,
            set_value('R_PWR', '10k'),
            'circuit:mode:lit:current:D_PWR',
            to='fail',
            says=('D_PWR carries as little as 0.093 mA, at least 1 mA expected',),
        )

    def test_compiled_rows_equal_the_source_rows_and_the_report_has_a_section(self):
        board = build()
        with mock.patch.dict(
            os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}
        ):
            data = compile_design('circuit_mode_fixture', {}, project=PROJECT.root)[0]
        strip = lambda rows: [
            dict(row, evidence=dict(row['evidence'], netlist=None)) for row in json.loads(json.dumps(rows))
        ]
        self.assertEqual(strip(circuit.findings(data)), strip(board.circuit_report()))
        recorded = {row['id']: row['status'] for row in json.loads(data['intent_json'])['annotation_findings']}
        self.assertEqual((recorded[LEVEL], recorded[ASSUMED]), ('pass', 'unverified'))
        collected = report.collect(board)
        self.assertEqual(
            collected['modes']['circuit_mode_fixture'][2:4],
            [
                dict(mode='clash', expectation='margin', row=MARGIN, status='pass', solved='0.129..0.146 V'),
                dict(mode='clash', expectation='contention', row=CONTENTION, status='pass', solved='1.336..1.505 mA'),
            ],
        )
        self.assertEqual(collected['summary']['blocking'], [])  # preconditions are class Unknown
        self.assertIn(
            '| reset | level | circuit:mode:reset:level:SRC_EN | pass | 0.001..0.001 V |', report.markdown(collected)
        )


if __name__ == '__main__':
    unittest.main()


class ChargerReverseGuard(unittest.TestCase):
    """reverse_polarity(backfed=True, guard=) and expect.ratings on a battery line a charger holds up: Q1 in the
    line, Q2 the gate guard, Q3 the ground-referenced detector that drives it."""

    P = dict(vgs_th=(0.5, 1.3), vgs_on=2.5, rds_on=0.085, vgs_max=12.0, vds_max=30.0, body_vf=(0.7, 1.0))
    N = dict(vgs_th=(0.65, 1.45), vgs_on=2.5, rds_on=0.048, vgs_max=12.0, vds_max=30.0, body_vf=(0.7, 1.0))

    def board(self, guard_gate='GG', q2=None):
        parts = dict(
            Q1=part('P', {1: 'GATE', 2: 'VBAT', 3: 'BAT'}),
            Q2=part('P', {1: guard_gate, 2: 'VBAT', 3: 'GATE'}),
            Q3=part('N', {1: 'GND', 2: 'BAT', 3: 'GG'}),
            R1=R('100k', 'GATE', 'GND'),
            R2=R('100k', 'VBAT', 'GG'),
        )
        devices = dict(Q1=fet(pmos, **self.P), Q2=fet(pmos, **(q2 or self.P)), Q3=fet(nmos, **self.N))
        return graph(parts, devices, rails={'GND': 0})

    def states(self, g, bat, vbat):
        m = mode(rails={'GND': [0, 0.0], 'BAT': list(bat), 'VBAT': list(vbat)})
        return {ref: solve(g, m, refs=[ref])['states'][ref] for ref in ('Q1', 'Q2', 'Q3')}

    def test_guard_holds_the_line_fet_off_reversed_and_on_forward(self):
        g = self.board()
        self.assertEqual(self.states(g, (-3.625, 0.1724), (2.225, 1.0)), dict(Q1=['off'], Q2=['on'], Q3=['on']))
        self.assertEqual(self.states(g, (3.625, 0.1724), (3.725, 0.1946)), dict(Q1=['on'], Q2=['off'], Q3=['off']))

    def test_ratings_judge_both_voltages_at_every_corner(self):
        scope = Scope()
        m = modes.mode(scope, 'reversed')
        m.rail('GND', 0).rail('BAT', -3.625, tol=0.1724).rail('VBAT', 2.225, tol=1.0)
        m.expect.ratings('Q2')
        items = json.loads(json.dumps(scope.items))
        ok = modes.evaluate(self.board(), items)[0]
        self.assertEqual(
            (ok['status'], ok['evidence']['checks'][0]['value']), ('unverified', '|Vgs| up to 8.7 V, |Vds| up to 0 V')
        )  # no fitted part declared
        low = modes.evaluate(self.board(q2=dict(self.P, vgs_max=8.0)), items)[0]
        self.assertEqual((low['status'], low['reason']), ('fail', 'Q2 |Vgs| reaches 8.7 V, rated 8 V (vgs_max).'))
        none = modes.evaluate(self.board(q2={k: v for k, v in self.P.items() if k != 'vds_max'}), items)[0]
        self.assertEqual(
            (none['status'], none['reason']),
            ('unverified', 'Q2: vds_max is not stated: state vds_max= in its device model.'),
        )

    def test_backfed_line_needs_its_guard(self):
        from pcbdc.circuit.contracts import evaluate

        def run(g, **more):
            params = dict(device='Q1', input='BAT', output='VBAT', return_net='GND', avoid=['R2'], **more)
            return evaluate(g, [dict(id='circuit:t', contract='reverse_polarity', params=params, source='t')])[0]

        g = self.board()
        self.assertNotEqual(run(g, backfed=True, guard='Q2')['status'], 'fail')
        self.assertIn('Fit a p-channel FET with its source on VBAT', run(g, backfed=True)['reason'])
        self.assertNotIn('guard', [c['what'] for c in run(g)['evidence']['checks']])  # not backfed: as before
        swapped = Graph(
            Netlist(
                't',
                {**g.netlist.parts, 'Q2': part('P', {1: 'GG', 2: 'GATE', 3: 'VBAT'})},
                rails={'GND': 'ground'},
                devices=g.netlist.devices,
            )
        )
        self.assertIn('source and drain are exchanged', run(swapped, backfed=True, guard='Q2')['reason'])
