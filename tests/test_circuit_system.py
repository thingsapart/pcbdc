# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Systems of several boards and control maps (pcbdc/circuit: system, maps, kinds/sequential; docs/circuit/internals.md
6, 13): the joined graph, end-to-end expectations and where they diverge, control maps and their export. Mutation
tests on the system fixture: two boards, a reversing flat cable, daughters on joints and a docked second unit."""

import json
import os
import tempfile
import unittest
from functools import reduce
from pathlib import Path
from unittest import mock

from pcbdc import circuit
from pcbdc.board import DesignError
from pcbdc.circuit import Evidence, Graph, Netlist, connector, report, shift_register
from pcbdc.circuit import spec as plugins
from pcbdc.circuit.__main__ import main
from pcbdc.circuit.graph import part
from pcbdc.circuit.system import (
    SCHEMA,
    System,
    diverge,
    facing,
    mapping,
    move_joint,
    on,
    reorient,
    reverse_map,
    reversed_,
    straight,
)
from pcbdc.circuit.testing import flips, model, refit, remove, rewire, set_value, strip_evidence, swap_pads
from pcbdc.compiler import compile_design
from pcbdc.project import Project

PROJECT = Project.open(Path(__file__).parent / 'project')
FIXTURE = PROJECT.module('circuit_system_fixture')
unit, pair = FIXTURE.unit, FIXTURE.pair
LINK, BACK, DOCK = 'system:pair:connects:link-a-to-b', 'system:pair:connects:link-b-to-a', 'system:pair:mate:dock'
CABLE, LANDS, TX1 = (
    'system:unit:pin-map:panel-cable',
    'system:unit:pin-map:right-lands',
    'system:unit:connects:tx1-to-dock',
)
SUPPLY, OFF, KEYS, ENC = (
    'system:unit:connects:left-sensor-supply',
    'system:unit:not-fed:right-sensor-off',
    'system:unit:scan-map:keys',
    'system:unit:encoder-map:enc1',
)
EXCHANGED = (rewire('J_S3.1', 'DOCK_IN'), rewire('J_S4.1', 'TX_L'))  # IN and OUT exchanged on a daughter's lands


def both(*mutations):
    return lambda netlist: reduce(lambda changed, mutation: mutation(changed), mutations, netlist)


def rows(system):
    return {row['id']: row for row in system.findings()}


def ends(n, *nets, ref='J', mpn='CON'):
    """A hand-built board: a connector of n contacts on the given nets."""
    evidence = Evidence('Maker', mpn, 'fixture', source='datasheet', reviewed='test', checked=('pads',))
    return Netlist(
        'board',
        {ref: part('connector', dict(enumerate(nets, 1)), fitted=dict(mpn=mpn))},
        devices={ref: connector(range(1, n + 1), evidence=evidence)},
    )


def two(map, *, cable=True, **orientation):
    """Two hand-built boards, contacts 1 to 4 on P, N, X, Y, joined by a cable or a mate."""
    system = System('two')
    a, b = system.board('a', ends(4, 'P', 'N', 'X', 'Y')), system.board('b', ends(4, 'P', 'N', 'X', 'Y'), **orientation)
    (system.cable if cable else system.mate)('link', a['J'], b['J'], map)
    return system, a, b


class Join(unittest.TestCase):
    def test_every_row_of_the_fixture_passes(self):
        found = rows(unit())
        self.assertEqual(
            {row['status'] for row in found.values()},
            {'pass'},
            [(i, r['reason']) for i, r in found.items() if r['status'] != 'pass'],
        )
        self.assertEqual(
            list(found),
            [
                'system:unit:mate:ffc',
                'system:unit:mate:left-joints',
                'system:unit:mate:right-joints',
                CABLE,
                LANDS,
                TX1,
                SUPPLY,
                OFF,
                'system:unit:isolated:link-lines',
                KEYS,
                ENC,
            ],
        )
        found = rows(pair())
        self.assertEqual(
            {row['status'] for row in found.values()},
            {'pass'},
            [(i, r['reason']) for i, r in found.items() if r['status'] != 'pass'],
        )
        self.assertEqual(
            [i for i in found if ':mate:' not in i], [LINK, BACK, 'system:pair:not-fed:sensors-off']
        )  # a unit's own rows are the unit's

    def test_row_shape_and_evidence(self):
        row = rows(pair())[LINK]
        evidence, check = row['evidence'], row['evidence']['checks'][-1]
        self.assertEqual(
            (
                row['cls'],
                row['text'],
                evidence['system'],
                evidence['expectation'],
                evidence['name'],
                evidence['source'].split(':')[0],
            ),
            (
                'hard',
                'link-a-to-b: A/main/U1.TX1 connects to B/main/U1.RX0',
                'pair',
                'connects',
                'link-a-to-b',
                'circuit_system_fixture.py',
            ),
        )
        self.assertEqual(
            sorted(evidence['instances']), [f'{u}/{b}' for u in 'AB' for b in ('left', 'main', 'panel', 'right')]
        )
        netlist = FIXTURE.main().circuit.netlist()
        self.assertEqual(
            evidence['instances']['A/main'],
            dict(board='circuit_system_main', variant=None, netlist=dict(stage='source', sha256=netlist.sha256)),
        )
        self.assertEqual(
            evidence['expected'], dict(a='A/main/U1.TX1', b='B/main/U1.RX0', max_ohm=100, through=['A/right/R_OUT'])
        )
        self.assertEqual(
            (check['what'], check['ohms'], [m['mate'] for m in check['mates']]),
            ('conducts', 100.0, ['A/ffc', 'A/right-joints', 'dock', 'B/left-joints', 'B/ffc']),
        )
        self.assertEqual(
            check['mates'][0]['b'],
            dict(ref='A/panel/J_MAIN', contact='5', word='contact', pads=['5'], node='A/panel/LINK1_TX'),
        )
        self.assertEqual(
            sorted(evidence['devices']),
            [
                'A/main/J_PANEL',
                'A/main/U1',
                'A/panel/J_MAIN',
                'A/panel/J_R5',
                'A/right/J_DOCK',
                'A/right/J_S3',
                'A/right/R_OUT',
                'B/left/J_DOCK',
                'B/left/J_S4',
                'B/main/J_PANEL',
                'B/main/U1',
                'B/panel/J_L4',
                'B/panel/J_MAIN',
            ],
        )  # the parts on the path
        self.assertEqual(evidence['devices']['A/right/J_DOCK']['fitted']['mpn'], 'DOCK-4')
        json.dumps(row)

    def test_the_joined_graph_adds_mate_elements_only(self):
        system = pair()
        graph, boards = system.graph(), {name: Graph(make().circuit.netlist()) for name, make in FIXTURE.BOARDS.items()}
        mates = [e for e in graph.elements if e.kind == 'MATE']
        own = 2 * (len(boards['main'].elements) + len(boards['panel'].elements) + 2 * len(boards['daughter'].elements))
        self.assertEqual((len(graph.elements) - len(mates), len(mates)), (own, 2 * (14 + 7 + 7) + 4))
        self.assertEqual(
            sorted(graph.netlists), sorted(f'{u}/{b}' for u in 'AB' for b in ('main', 'panel', 'left', 'right'))
        )
        dock = next(e for e in mates if e.ref == 'dock')
        self.assertEqual(
            (dock.a, dock.b, dock.pads, dock.value['kind']), ('A/right/DOCK_OUT', 'B/left/DOCK_IN', ('1', '4'), 'mate')
        )
        self.assertEqual(
            graph.conducts('A/main/TX1', 'B/main/RX0', through=['A/ffc', 'dock'])['status'], 'pass'
        )  # a mate is selected by its path
        self.assertEqual(
            graph.blocks('A/main/TX1', 'B/main/RX0', avoid=['ffc'])['status'], 'pass'
        )  # or by its name, in every unit

    def test_names_are_checked_when_they_are_given(self):
        system = unit()
        main, panel = system.board('m2', FIXTURE.main()), system.board('p2', FIXTURE.panel(), mirrored=True)
        self.assertEqual(
            (main['U1'], main.pin('U1.TX1'), main.pad('J_PANEL.3'), main.net('SCK'), main.pins('U1', 'ROW0', 'ROW1')),
            ('m2/U1', 'm2/U1.TX1', 'm2/J_PANEL.3', 'm2/SCK', ['m2/U1.ROW0', 'm2/U1.ROW1']),
        )
        for wrong in (
            lambda: main['U9'],
            lambda: main.pin('U1.NOPE'),
            lambda: main.net('NOPE'),
            lambda: main.pad('J_PANEL.99'),
            lambda: system.board('m2', FIXTURE.main()),
            lambda: system.board('m3', FIXTURE.main(), rotated=90),
            lambda: system.cable('ffc', main['J_PANEL'], panel['J_MAIN'], straight(14)),
            lambda: system.expect.connects('x', 'nowhere/U1.TX1', main.net('SCK')),
            lambda: system.expect.connects('tx1-to-dock', main.pin('U1.TX1'), main.net('SCK')),
            lambda: reverse_map('nothing')(system),
            lambda: mapping({1: 2, 3: 2}),
            lambda: system.joint('j', [main.pad('J_PANEL.1')], []),
        ):
            with self.assertRaises(DesignError):
                wrong()
        inner = pair().members['A'].source
        inner.expect.connects('later', 'main/U1.TX1', 'main/J_PANEL.10')
        self.assertNotIn('system:unit:connects:later', rows(pair()))

    def test_boards_netlists_and_compiled_designs_as_instances(self):
        with mock.patch.dict(
            os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}
        ):
            design = compile_design('circuit_system_fixture', dict(board='daughter'), project=PROJECT.root)[0]
        daughter, system = FIXTURE.daughter(), System('s')
        with PROJECT.activate():
            by_module = system.board('module', 'circuit_system_fixture', build_args=dict(board='daughter'))
        wired = system.board('wired', daughter, design=design, dnp=('R_OUT',))
        system.board('netlist', daughter.circuit.netlist())
        system.board('design', design)
        system.joint('stack', {by_module.pad('J_S3.1'): wired.pad('J_S3.1')})
        graph = system.graph()
        self.assertEqual(
            [(path, n.stage, n.board) for path, n in graph.netlists.items()],
            [
                (path, stage, 'circuit_system_daughter')
                for path, stage in (
                    ('module', 'source'),
                    ('wired', 'compiled'),
                    ('netlist', 'source'),
                    ('design', 'compiled'),
                )
            ],
        )
        self.assertEqual(
            (
                graph.parts['wired/R_OUT']['populated'],
                graph.parts['module/R_OUT']['populated'],
                graph.devices['wired/U_SENSE'].kind,
                'design/U_SENSE' in graph.devices,
            ),
            (False, True, 'ic', False),
        )  # DNP per instance; a design compiled without declarations carries no device
        self.assertEqual(graph.conducts('module/DOCK_OUT', 'wired/TX_L')['status'], 'pass')
        self.assertEqual((len(system.boards()), system.boards()[1] is daughter), (2, True))  # each Board once


class Maps(unittest.TestCase):
    """Contact maps and the one-dimensional orientation model."""

    def test_stated_maps(self):
        for map, met in ((straight(4), 'b/P'), (reversed_(4), 'b/Y'), (mapping({1: 3, 3: 1}), 'b/X')):
            graph = two(map)[0].graph()
            self.assertEqual(graph.conducts('a/P', met)['status'], 'pass', map)

    def test_facing_follows_the_orientation_of_the_instances(self):
        for orientation, flip, met in (
            (dict(), False, 'b/P'),
            (dict(rotated=180), False, 'b/Y'),
            (dict(mirrored=True), False, 'b/Y'),
            (dict(rotated=180, mirrored=True), False, 'b/P'),
            (dict(), True, 'b/Y'),
            (dict(rotated=180), True, 'b/P'),
        ):
            system = two(facing(4, flip=flip), **orientation)[0]
            self.assertEqual(
                (system.graph().conducts('a/P', met)['status'], rows(system)['system:two:mate:link']['status']),
                ('pass', 'pass'),
                orientation,
            )
        nested = System('outer')
        inner = nested.unit('u', two(facing(4))[0], rotated=180)
        other = nested.board('c', ends(4, 'P', 'N', 'X', 'Y'))
        nested.mate('top', inner['a']['J'], other['J'], facing(4))
        self.assertEqual(nested.graph().conducts('u/a/P', 'c/Y')['status'], 'pass')  # the unit's turn turns its boards
        row = rows(two(facing(3))[0])['system:two:mate:link']
        self.assertEqual(
            (row['status'], row['reason']),
            ('fail', 'Facing(3) of link needs 3 contacts in order on each side, found 4 and 4.'),
        )

    def test_a_stated_map_of_a_mate_is_compared_with_the_orientation(self):
        self.assertEqual(rows(two(straight(4), cable=False)[0])['system:two:mate:link']['status'], 'pass')
        self.assertEqual(rows(two(reversed_(4), cable=False, rotated=180)[0])['system:two:mate:link']['status'], 'pass')
        self.assertEqual(
            rows(two(reversed_(4))[0])['system:two:mate:link']['status'], 'pass'
        )  # a cable decides its own map
        row = rows(two(reversed_(4), cable=False)[0])['system:two:mate:link']
        self.assertEqual(
            (row['status'], row['reason']),
            (
                'fail',
                'The stated map of link lets a/J contact 1 meet contact 4 of b/J; by the contact order of the '
                'connectors and the orientation of a and b it faces contact 1 (4 contacts differ).',
            ),
        )
        flips(
            self,
            pair,
            reverse_map('dock'),
            DOCK,
            to='fail',
            says=(
                'The stated map of dock lets A/right/J_DOCK contact 1 meet contact 1 of B/left/J_DOCK',
                'it faces contact 4',
            ),
            also=(LINK, BACK),
        )

    def test_a_joint_with_stated_pairs_is_compared_with_the_orientation(self):
        system = unit()
        del system.mates['right-joints']
        lands = lambda board, ref, order: [f'{board}/{ref}{k}.1' for k in order]
        system.joint(
            'right-joints',
            lands('panel', 'J_R', range(1, 8)),
            lands('right', 'J_S', range(1, 8)),
            stated=dict(zip(lands('panel', 'J_R', range(1, 8)), lands('right', 'J_S', range(7, 0, -1)))),
        )
        flips(
            self,
            lambda: system,
            reorient('right', rotated=0),
            'system:unit:mate:right-joints',
            to='fail',
            says=(
                'The stated map of right-joints lets panel/J_R1.1 meet right/J_S7.1; by the order of its pads and the orientation of panel and right '
                'it faces right/J_S1.1 (6 pads differ).',
            ),
        )  # the stated pairs are made: no other row changes
        with self.assertRaisesRegex(DesignError, 'stated pairs only beside `to`'):
            system.joint('again', {'panel/J_R1.1': 'right/J_S7.1'}, stated={'panel/J_R1.1': 'right/J_S7.1'})

    def test_contacts_that_do_not_exist_and_unverified_pad_maps(self):
        system, a, b = two(mapping({1: 9}))
        row = rows(system)['system:two:mate:link']
        self.assertEqual((row['status'], row['reason']), ('fail', 'b/J (connector) has no role or pad 9.'))
        system = System('s')
        a, b = (
            system.board('a', ends(2, 'P', 'N')),
            system.board('b', Netlist('other', {'J': part('header', {1: 'P', 2: 'N'})})),
        )
        system.mate('link', a['J'], b['J'], straight(2))
        row = rows(system)['system:s:mate:link']
        self.assertEqual(
            (row['status'], row['reason']),
            ('unverified', "b/J has no device model: declare board.device('b/J', connector(...))."),
        )
        flips(
            self,
            unit,
            on('main', strip_evidence('J_PANEL')),
            'system:unit:mate:ffc',
            to='unverified',
            says=('main/J_PANEL: the device model has no evidence',),
            also=(CABLE, TX1, KEYS, ENC),
        )  # every row whose path crosses the cable rests on the connector's pad map


class EndToEnd(unittest.TestCase):
    """Each mutation fails the rows it must, and the reason names the contact where the two ends part."""

    def test_reversed_cable(self):
        flips(
            self,
            unit,
            reverse_map('ffc'),
            TX1,
            to='fail',
            also=(CABLE, SUPPLY, KEYS, ENC),
            says=(
                'main/U1 TX1 (pad 10) does not reach right/J_DOCK contact 1 (pad 1): main/J_PANEL contact 10 (main/TX1) meets panel/J_MAIN contact 10 (panel/SCK) through ffc; '
                'right/J_DOCK contact 1 (pad 1) is reached from panel/J_MAIN contact 5 (panel/LINK1_TX), which meets main/J_PANEL contact 5 (main/SCK).',
            ),
        )
        flips(
            self,
            pair,
            reverse_map('A/ffc'),
            LINK,
            to='fail',
            also=(BACK,),
            says=(
                'A/main/J_PANEL contact 10 (A/main/TX1) meets A/panel/J_MAIN contact 10 (A/panel/SCK) through A/ffc; B/main/U1 RX0 (pad 9) is reached from '
                'A/panel/J_MAIN contact 5 (A/panel/LINK1_TX)',
            ),
        )
        row = rows(reverse_map('A/ffc')(pair()))[LINK]
        self.assertEqual(
            row['evidence']['checks'][-1]['diverge'],
            [
                dict(
                    mate='A/ffc',
                    kind='cable',
                    arrives=dict(ref='A/main/J_PANEL', contact='10', word='contact', pads=['10'], node='A/main/TX1'),
                    meets=dict(ref='A/panel/J_MAIN', contact='10', word='contact', pads=['10'], node='A/panel/SCK'),
                    expected=dict(
                        ref='A/panel/J_MAIN', contact='5', word='contact', pads=['5'], node='A/panel/LINK1_TX'
                    ),
                    expected_from=dict(
                        ref='A/main/J_PANEL', contact='5', word='contact', pads=['5'], node='A/main/SCK'
                    ),
                )
            ],
        )
        self.assertIn('A/panel/J_MAIN', row['evidence']['devices'])
        flips(
            self,
            pair,
            reverse_map('ffc'),
            LINK,
            to='fail',
            also=(BACK,),
            says=(  # both cables: each end is carried into its own panel only
                'it is carried as far as A/panel/J_MAIN contact 10 (A/panel/SCK); B/main/U1 RX0 (pad 9) is reached from B/panel/J_MAIN contact 9 (B/panel/LOAD_N)',
            ),
        )
        flips(
            self,
            unit,
            move_joint('ffc', 5, 6),
            CABLE,
            to='fail',
            says=(
                'main/SCK does not reach panel/SCK: main/J_PANEL contact 5 (main/SCK) meets panel/J_MAIN contact 9 (panel/LOAD_N) through ffc',
            ),
        )

    def test_rotated_daughter(self):
        said = (
            'A/panel/J_R5 pad 1 (A/panel/LINK1_TX) meets A/right/J_S5 pad 1 (A/right/SENSE_SDO) through A/right-joints; B/main/U1 RX0 (pad 9) is reached from '
            'A/right/J_S3 pad 1 (A/right/TX_L), which meets A/panel/J_R3 pad 1 (not connected).'
        )
        flips(self, pair, reorient('A/right', rotated=0), LINK, to='fail', says=(said,), also=(DOCK,))
        flips(self, pair, reorient('A/right', mirrored=True), LINK, to='fail', says=(said,), also=(DOCK,))
        flips(
            self,
            unit,
            reorient('right', rotated=0),
            LANDS,
            to='fail',
            also=(TX1, OFF),
            says=(
                'panel/LINK1_TX does not reach right/TX_L: panel/J_R5 pad 1 (panel/LINK1_TX) meets right/J_S5 pad 1 (right/SENSE_SDO) through right-joints',
            ),
        )
        flips(
            self,
            unit,
            reorient('right', rotated=0),
            OFF,
            to='fail',
            also=(LANDS, TX1),
            says=(  # the transmit line now drives the unpowered sensor
                'right/U_SENSE sdo (pad 3) is fed from main/TX1: ffc (pad 10 -> 5, panel/LINK1_TX), right-joints (pad 1 -> 1, right/SENSE_SDO).',
            ),
        )

    def test_in_and_out_exchanged_on_the_lands_of_one_board(self):
        flips(
            self,
            unit,
            on('right', both(*EXCHANGED)),
            LANDS,
            to='fail',
            also=(TX1,),
            says=(
                'panel/LINK1_TX does not reach right/TX_L: panel/J_R5 pad 1 (panel/LINK1_TX) meets right/J_S3 pad 1 (right/DOCK_IN) through right-joints; '
                'right/TX_L is reached from right/J_S4 pad 1 (right/TX_L), which meets panel/J_R4 pad 1 (panel/LINK1_RX).',
            ),
        )
        flips(
            self,
            unit,
            move_joint('right-joints', 'panel/J_R4.1', 'panel/J_R5.1'),
            LANDS,
            to='fail',
            also=(TX1,),
            says=('panel/J_R5 pad 1 (panel/LINK1_TX) meets right/J_S4 pad 1 (right/DOCK_IN) through right-joints',),
        )
        # End to end the exchanged line runs on along the twin line through every mate: any of them explains it, and the row says so.
        flips(
            self,
            pair,
            on('A/right', both(*EXCHANGED)),
            LINK,
            to='fail',
            also=(BACK,),
            says=(
                'the two sides arrive on different contacts at 5 mates, and an exchange at any one of them explains it; nearest to A/main/TX1 first: A/ffc: ',
                'A/right-joints: A/panel/J_R5 pad 1 (A/panel/LINK1_TX) meets A/right/J_S3 pad 1 (A/right/DOCK_IN), B/main/U1 RX0 (pad 9) is reached from A/right/J_S4 pad 1 (A/right/TX_L)',
                'dock: ',
                'B/left-joints: ',
                'B/ffc: ',
            ),
        )
        found = rows(on('A/right', both(*EXCHANGED))(pair()))[LINK]['evidence']['checks'][-1]['diverge']
        self.assertEqual([p['mate'] for p in found], ['A/ffc', 'A/right-joints', 'dock', 'B/left-joints', 'B/ffc'])

    def test_broken_line_and_resistance(self):
        flips(
            self,
            pair,
            on('B/left', rewire('J_S4.1', None)),
            LINK,
            to='fail',
            says=(
                'it is carried as far as B/left/J_DOCK contact 4 (B/left/DOCK_IN); B/main/U1 RX0 (pad 9) is reached from B/left/J_S4 pad 1 (not connected); nothing joins the two on B/left',
            ),
        )
        flips(
            self,
            pair,
            on('A/right', rewire('R_OUT.1', None)),
            LINK,
            to='fail',
            says=('it is carried as far as A/right/J_S3 pad 1 (A/right/TX_L)',),
        )
        flips(
            self,
            pair,
            on('A/right', set_value('R_OUT', '1k')),
            LINK,
            to='fail',
            says=('through 1000 ohm at least, more than 100',),
        )
        system = pair()
        system.expect.connects('direct', 'A/main/U1.TX1', 'B/main/U1.RX0', through='B/left/R_OUT')
        self.assertEqual(
            rows(system)['system:pair:connects:direct']['status'], 'fail'
        )  # the path runs through A's resistor, not B's

    def test_not_fed(self):
        flips(
            self,
            unit,
            on('panel', rewire('J_R7.1', '3V3')),
            OFF,
            to='fail',
            says=('right/U_SENSE vdd (pad 1) is fed from panel/3V3: right-joints (pad 1 -> 1, right/SENSE_VDD).',),
        )
        flips(
            self,
            unit,
            on('panel', rewire('J_R3.1', 'SCK')),
            OFF,
            to='fail',
            says=('right/U_SENSE sdo (pad 3) is fed from main/SCK: ffc (pad 5 -> 10, panel/SCK)',),
        )
        flips(
            self,
            pair,
            on('A/panel', rewire('J_R7.1', '3V3')),
            'system:pair:not-fed:sensors-off',
            to='fail',
            says=('A/right/U_SENSE vdd (pad 1) is fed from A/panel/3V3',),
        )
        system = unit()
        system.expect.not_fed('left', 'left/U_SENSE.vdd')
        system.expect.not_fed('pulled', 'right/U_SENSE.gnd')
        found = rows(system)
        self.assertEqual(
            (
                found['system:unit:not-fed:left']['status'],
                found['system:unit:not-fed:left']['reason'],
                found['system:unit:not-fed:pulled']['status'],
            ),
            (
                'fail',
                'left/U_SENSE vdd (pad 1) is fed from panel/3V3: left-joints (pad 1 -> 1, left/SENSE_VDD).',
                'pass',
            ),
        )  # ground does not feed
        unknown = on('right', rewire('J_S6.1', 'SENSE_VDD'))(unit())
        unknown.members['panel'].source.parts['X1'] = part('unknown', {1: None, 2: None})
        unknown = on('panel', both(rewire('J_R2.1', 'XN'), rewire('X1.1', 'XN')))(unknown)
        row = rows(unknown)[OFF]
        self.assertEqual(
            (row['status'], row['reason']),
            ('unverified', "panel/X1 has no device model: declare board.device('panel/X1', ...)."),
        )

    def test_isolated_and_pair_polarity(self):
        system, a, b = two(straight(4))
        system.expect.isolated('p-n', a.net('P'), b.net('N'))
        system.expect.pair_polarity('pair', (a.net('P'), a.net('N')), (b.net('P'), b.net('N')))
        make = lambda: system
        flips(
            self,
            make,
            move_joint('link', 1, 2),
            'system:two:pair-polarity:pair',
            to='fail',
            also=('system:two:isolated:p-n',),
            says=(
                'P and N arrive exchanged: a/P reaches b/N and a/N reaches b/P',
                'a/J contact 1 (a/P) meets b/J contact 2 (b/N) through link; b/P is reached from b/J contact 1 (b/P)',
            ),
        )
        flips(
            self,
            make,
            move_joint('link', 1, 2),
            'system:two:isolated:p-n',
            to='fail',
            also=('system:two:pair-polarity:pair',),
            says=('a/P conducts to b/N: link (pad 1 -> 2, b/N)',),
        )
        flips(
            self,
            make,
            move_joint('link', 1, 3),
            'system:two:pair-polarity:pair',
            to='fail',
            says=('a/J contact 1 (a/P) meets b/J contact 3 (b/X) through link',),
        )

    def test_diverge_is_a_function_of_the_graph(self):
        graph = reverse_map('ffc')(unit()).graph()
        found = diverge(graph, 'main/TX1', 'right/DOCK_OUT')
        self.assertEqual(
            (
                [p['mate'] for p in found['parts']],
                found['parts'][0]['meets']['node'],
                found['parts'][0]['expected']['node'],
            ),
            (['ffc'], 'panel/SCK', 'panel/LINK1_TX'),
        )

    def test_registered_contracts_and_extensions_on_a_system(self):
        @plugins.extension('probe')
        def probe(spec, pin, net):
            return spec.declare(
                'circuit_probes',
                f'circuit:probe:{spec.pin(pin)}',
                'soft',
                'probe',
                pin=spec.pin(pin),
                net=spec.net(net),
            )

        @plugins.evaluator('circuit_probes')
        def probes(graph, items):
            return [
                circuit.row(graph, item['id'], [graph.on_net(*item['pin'].rpartition('.')[::2], item['net'])])
                for item in items
            ]

        for table, name in ((plugins.EXTENSIONS, 'probe'), (plugins.EVALUATORS, 'circuit_probes')):
            self.addCleanup(table.pop, name)
        system = pair()
        self.assertEqual(system.probe('A/main/U1.TX1', 'A/main/TX1'), 'system:pair:probe:A/main/U1.TX1')
        self.assertEqual(
            system.expect.series_element(
                a='A/right/J_S3.1', b='A/right/J_DOCK.1', through=('A/right/R_OUT',), max_ohm=100
            ),
            'system:pair:series-element:A/right/R_OUT',
        )
        self.assertEqual(
            system.expect.path('A/main/TX1', 'B/main/RX0', through=('A/right/R_OUT',)),
            'system:pair:path:A/main/TX1+B/main/RX0',
        )
        found = rows(system)
        self.assertEqual(
            [
                (found[i]['status'], found[i]['cls'])
                for i in (
                    'system:pair:probe:A/main/U1.TX1',
                    'system:pair:series-element:A/right/R_OUT',
                    'system:pair:path:A/main/TX1+B/main/RX0',
                )
            ],
            [('pass', 'soft'), ('pass', 'hard'), ('pass', 'hard')],
        )
        with self.assertRaises(DesignError):
            system.expect.path('A/main/TX1', 'B/main/NOPE')


class ControlMaps(unittest.TestCase):
    def test_exchanged_columns_and_chain(self):
        flips(
            self,
            unit,
            on('panel', swap_pads('U_SR1', 1, 2)),
            KEYS,
            to='fail',
            says=('SW02 and SW03, SW12 and SW13 are exchanged: column 2 ↔ 3.',),
        )
        chain = both(
            rewire('U_SR1.5', 'SR_LINK'),
            rewire('U_SR1.6', 'GND'),
            rewire('U_SR2.5', 'MISO'),
            rewire('U_SR2.6', 'SR_LINK'),
        )
        flips(
            self,
            unit,
            on('panel', chain),
            KEYS,
            to='fail',
            says=('SW00 and SW04, SW10 and SW14 are exchanged: column 0 ↔ 4.', 'column 3 ↔ 7'),
        )
        flips(
            self,
            unit,
            on('panel', rewire('SW04.2', 'COL5')),
            KEYS,
            to='fail',
            says=('SW04 is read at row 0, column 5, stated row 0, column 4.',),
        )
        flips(
            self,
            unit,
            on('panel', both(rewire('D00.1', 'ROW1'), rewire('D10.1', 'ROW0'))),
            KEYS,
            to='fail',
            says=('SW00 and SW10 are exchanged: row 0 ↔ 1.',),
        )
        flips(
            self,
            unit,
            on('panel', rewire('U_SR2.5', None)),
            KEYS,
            to='fail',
            says=('No serial output of panel/U_SR2 reaches panel/SR_LINK.',),
        )
        flips(
            self,
            unit,
            on('panel', remove('SW11')),
            KEYS,
            to='fail',
            says=('panel/SW11 is not fitted', 'SW11 closes no path from a row to a column'),
        )

    def test_diodes(self):
        flips(
            self,
            unit,
            on('panel', swap_pads('D13', 1, 2)),
            KEYS,
            to='fail',
            says=('SW13 conducts from column 3 to row 1 only: its diode is reversed (panel/D13).',),
        )
        flips(
            self,
            unit,
            on('panel', both(remove('D13'), rewire('SW13.1', 'ROW1'))),
            KEYS,
            to='fail',
            says=('SW13 conducts both ways between row 1 and column 3: no diode on its path.',),
        )
        flips(
            self,
            unit,
            on('panel', strip_evidence('D13')),
            KEYS,
            to='unverified',
            says=('panel/D13: the device model has no evidence',),
        )

    def test_exchanged_encoder_phases(self):
        flips(
            self,
            unit,
            on('panel', swap_pads('ENC1', 1, 2)),
            ENC,
            to='fail',
            says=(
                'panel/ENC1 A and B are exchanged: A (pad 1) reaches main/U1.ENC_B, B (pad 2) reaches main/U1.ENC_A.',
            ),
        )
        flips(
            self,
            unit,
            on('panel', swap_pads('ENC1', 1, 4)),
            ENC,
            to='fail',
            says=(
                'panel/ENC1 A and push are exchanged: A (pad 1) reaches main/U1.ENC_SW, push (pad 4/5) reaches main/U1.ENC_A.',
            ),
        )
        flips(
            self,
            unit,
            on('panel', rewire('ENC1.3', None)),
            ENC,
            to='fail',
            says=('panel/ENC1 common (pad 3) does not reach panel/GND.',),
        )
        flips(
            self,
            unit,
            on('panel', rewire('ENC1.5', None)),
            ENC,
            to='fail',
            says=('panel/ENC1 push (pad 5) does not reach panel/GND.',),
        )
        flips(
            self,
            unit,
            on('panel', rewire('ENC1.2', None)),
            ENC,
            to='fail',
            says=('panel/ENC1 B (pad 2) reaches none of the stated pins, stated main/U1.ENC_B.',),
        )
        flips(
            self,
            unit,
            on('panel', strip_evidence('ENC1')),
            ENC,
            to='unverified',
            says=('panel/ENC1: the device model has no evidence',),
        )
        flips(
            self,
            unit,
            on('panel', refit('ENC1', mpn='OTHER')),
            ENC,
            to='unverified',
            says=('panel/ENC1: fitted OTHER; evidence is for ENC-1',),
        )

    def test_export_equals_the_stated_map(self):
        system = unit()
        with tempfile.TemporaryDirectory() as tmp:
            data = system.export_maps(tmp)
            self.assertEqual(json.loads(Path(tmp, 'unit-control-map.json').read_text()), data)
            text = Path(tmp, 'unit-control-map.h').read_text()
            with self.assertRaises(DesignError) as refused:
                on('panel', swap_pads('U_SR1', 1, 2))(system).export_maps(tmp)
            self.assertIn('system:unit:scan-map:keys (fail): SW02 and SW03', str(refused.exception))
        keys, enc = data['maps']['keys'], data['maps']['enc1']
        self.assertEqual({e['control']: (e['drive'], e['bit']) for e in keys['entries']}, FIXTURE.KEYS)
        self.assertEqual(
            (data['schema'], data['system'], keys['row'], keys['kind']), (SCHEMA, 'unit', KEYS, 'scan_matrix')
        )
        self.assertEqual(
            data['netlists']['panel'],
            dict(
                board='circuit_system_panel',
                variant=None,
                stage='source',
                sha256=FIXTURE.panel().circuit.netlist().sha256,
            ),
        )
        self.assertEqual(
            keys['drive'],
            [
                dict(index=0, pin='main/U1.ROW0', pad='3', net='main/ROW0'),
                dict(index=1, pin='main/U1.ROW1', pad='4', net='main/ROW1'),
            ],
        )
        self.assertEqual(
            keys['sense'],
            dict(
                kind='shift_register',
                out=dict(pin='main/U1.MISO', pad='7', net='main/MISO'),
                chain=['panel/U_SR1', 'panel/U_SR2'],
                bits=8,
                bytes=1,
            ),
        )
        self.assertEqual(
            keys['entries'][13],
            dict(control='SW15', drive=1, bit=5, byte=0, bit_in_byte=5, drive_pad='4', read_pad='7'),
        )
        self.assertEqual(
            enc['entries'],
            [
                dict(control='a', pin='main/U1.ENC_A', pad='12', net='main/ENC_A'),
                dict(control='b', pin='main/U1.ENC_B', pad='13', net='main/ENC_B'),
                dict(control='push', pin='main/U1.ENC_SW', pad='14', net='main/ENC_SW'),
            ],
        )
        for line in (
            '#ifndef UNIT_CONTROL_MAP_H',
            f'   netlist panel: circuit_system_panel source sha256 {data["netlists"]["panel"]["sha256"]}',
            '#define KEYS_DRIVE_COUNT 2',
            '#define KEYS_SENSE_BITS 8',
            '#define KEYS_MAP(X) \\',
            '    X(SW15, 1, 5, 0, 5) \\',
            '    X(SW17, 1, 7, 0, 7)\n',
            '#define ENC1_A_PAD "12"  /* main/U1.ENC_A */',
        ):
            self.assertIn(line, text)

    def test_bit_order_comes_from_the_device_model(self):
        other = shift_register(
            dict(A=1, B=2, C=3, D=4), q=5, ser=6, clk=7, load=8, vcc=9, gnd=10, evidence=FIXTURE.SR.evidence
        )  # A first
        flips(
            self,
            unit,
            on('panel', model('U_SR1', other)),
            KEYS,
            to='fail',
            says=('SW00 and SW03, SW10 and SW13 are exchanged: column 0 ↔ 3.', 'column 1 ↔ 2'),
        )
        flips(
            self,
            unit,
            on('panel', model('U_SR1')),
            KEYS,
            to='unverified',
            says=("panel/U_SR1 has no device model: declare board.device('panel/U_SR1', shift_register(...))",),
        )

    def test_a_map_of_one_board_with_sense_pins_and_without_a_stated_map(self):
        board = FIXTURE.panel()
        stated = {f'SW{r}{c}': (r, c) for r in range(2) for c in range(2)}
        self.assertEqual(
            board.circuit.scan_matrix(
                'corner',
                switches=list(stated),
                drive=('J_MAIN.12', 'J_MAIN.11'),
                sense=('U_SR1.D', 'U_SR1.C'),
                expect=stated,
            ),
            'circuit:scan-map:corner',
        )
        board.circuit.scan_matrix(
            'open',
            switches=('SW07',),
            drive=('J_MAIN.12',),
            sense=board.circuit.shift_register('U_SR2', 'U_SR1', out='J_MAIN.8'),
            diode='drive-to-switch',
        )
        found = {row['id']: row for row in board.circuit_report()}
        self.assertEqual(
            (
                found['circuit:scan-map:corner']['status'],
                found['circuit:scan-map:open']['status'],
                found['circuit:scan-map:open']['reason'],
            ),
            ('pass', 'unverified', 'No map is stated for open: give expect={control: (row, column)}.'),
        )
        self.assertEqual(found['circuit:scan-map:open']['evidence']['derived']['entries'][0]['bit'], 7)
        flips(
            self,
            lambda: board,
            swap_pads('U_SR1', 3, 4),
            'circuit:scan-map:corner',
            to='fail',
            says=('SW00 and SW01, SW10 and SW11 are exchanged: column 0 ↔ 1.',),
        )
        with self.assertRaises(DesignError):
            board.circuit.scan_matrix(
                'bad', switches=('SW00',), drive=('J_MAIN.12',), sense=('U_SR1.D',), expect=dict(SW99=(0, 0))
            )


class Report(unittest.TestCase):
    def test_system_rows_beside_the_boards(self):
        subjects = FIXTURE.system()
        data = report.collect(subjects, name='fixture')
        self.assertEqual(
            data['subjects'], ['circuit_system_main', 'circuit_system_panel', 'circuit_system_daughter', 'unit', 'pair']
        )
        self.assertEqual(
            (
                data['summary']['fail'],
                data['summary']['unverified'],
                data['summary']['blocking'],
                len(data['inputs']['boards']),
            ),
            (0, 0, [], 3),
        )
        self.assertIn(
            dict(
                mate='dock',
                kind='mate',
                a='A/right/J_DOCK contact 1 (A/right/DOCK_OUT)',
                b='B/left/J_DOCK contact 4 (B/left/DOCK_IN)',
            ),
            data['mates']['pair'],
        )
        self.assertEqual(
            (sorted(data['mates']), sorted(data['maps']), len(data['mates']['unit']), len(data['maps']['unit'])),
            (['pair', 'unit'], ['unit'], 28, 19),
        )
        self.assertEqual(
            data['maps']['unit'][5],
            dict(map='keys', control='SW05', drive=0, drive_pad='3', bit=5, byte=0, read_pad='7'),
        )
        self.assertEqual(data['devices']['pair']['A/right/R_OUT']['value'], '100R')
        text = report.markdown(data)
        for line in (
            '| pair | pass | hard | `system:pair:connects:link-a-to-b` | 3 checks hold |',
            '## mates: unit',
            '## maps: unit',
            '| keys | SW05 | 0 | 3 | 5 | 0 | 7 |',
        ):
            self.assertIn(line, text)
        broken = report.collect([reverse_map('A/ffc')(subjects[-1])])
        self.assertEqual(
            (broken['summary']['blocking'], [c['id'] for c in broken['conflicts']]), ([LINK, BACK], [LINK, BACK])
        )
        self.assertIn('through A/ffc', report.markdown(broken))

    def test_command_line(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {'PCBDC_PROJECT': str(PROJECT.root)}),
            mock.patch('builtins.print'),
        ):
            self.assertEqual(main(['--system', 'circuit_system_fixture', '-n', 'fixture', '-o', tmp]), 0)
            data = json.loads(Path(tmp, 'fixture-circuit.json').read_text())
        self.assertEqual(
            (data['summary']['fail'], 'system:pair:connects:link-a-to-b' in [row['id'] for row in data['contracts']]),
            (0, True),
        )


if __name__ == '__main__':
    unittest.main()
