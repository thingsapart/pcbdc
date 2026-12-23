# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Circuit contracts, their authoring and their diagnostics, on the switch fixture and on hand-built netlists
(pcbdc/circuit: spec, contracts, testing.flips; docs/circuit/internals.md 5, 13)."""

import unittest
from collections import defaultdict
from functools import reduce
from pathlib import Path

from pcbdc import circuit
from pcbdc.board import At, Board, DesignError, Hard, Pin, Unknown
from pcbdc.circuit import Evidence, Graph, Netlist, array, bjt, diode, ic, nmos, pmos, port, resistor, spec
from pcbdc.circuit.contracts import BASELINE, evaluate
from pcbdc.circuit.graph import part
from pcbdc.circuit.testing import fit, flips, model, refit, remove, rewire, set_value, strip_evidence, swap_pads
from pcbdc.project import Project

FIXTURE = Project.open(Path(__file__).parent / 'project').module('circuit_switch_fixture')
build = FIXTURE.build
# The contracts this file mutates on the switch fixture: the basic, switching, protection and passive sections of
# pcbdc/circuit/contracts.py. tests/test_circuit_families.py covers every other contract of that file.
STAGE_1 = (
    *('path', 'no_path', 'pin_on', 'not_fitted', 'part_evidence'),
    *('open_drain_pulldown', 'low_side_switch', 'high_side_switch', 'bidirectional_isolation'),
    *('reverse_polarity', 'diode_orientation', 'clamp'),
    *('pull', 'series_element', 'divider'),
)
EVIDENCE = (BASELINE,)  # the baseline row lists every gap, so it changes with each
U5_GAP = 'register drivers; own datasheet not obtained'


def both(*mutations):
    return lambda netlist: reduce(lambda changed, mutation: mutation(changed), mutations, netlist)


def rows(board, mutation=None, **options):
    netlist = board.circuit.netlist(**options)
    return {row['id']: row for row in circuit.evaluate(mutation(netlist) if mutation else netlist, board.intent)}


def ev(mpn):
    return Evidence('Maker', mpn, 'SOT-23', source='datasheet', reviewed='name 2026-11-23', checked=('pads',))


def P(value, pads, mpn=None):
    return part(value, pads, fitted=dict(mpn=mpn) if mpn else None)


def run(contract, netlist, **params):
    """The row of one contract on a hand-built netlist."""
    item = dict(id='circuit:t', contract=contract, params=params, source='test')
    return evaluate(Graph(netlist), [item])[0]


# (mutation, row, new status, words of its reason, other rows that change). Positions of the checks each flips
# are collected; test_every_contract_and_every_check_is_mutated asserts that nothing is left out.
Q1, Q5, Q4, PAIR = (
    'circuit:open-drain-pulldown:Q1',
    'circuit:low-side-switch:Q5',
    'circuit:reverse-polarity:Q4',
    'circuit:bidirectional-isolation:Q2+Q3',
)
HIGH, LED, SERIES, CLAMP = (
    'circuit:high-side-switch:Q_BAT',
    'circuit:diode-orientation:D1',
    'circuit:series-element:R7',
    'circuit:clamp:U3',
)
PULL, DIVIDER, PATH, BACKFEED = (
    'circuit:pull:U2.3',
    'circuit:divider:VSYS_SENSE',
    'circuit:path:VIN+VSYS',
    'circuit:no-path:backfeed',
)
MATRIX = [
    # one transistor between two nodes: exchanged terminals, a gate elsewhere, the wrong or no model
    (swap_pads('Q1', 2, 3), Q1, 'fail', ('drain', 'pad 3', 'exchanged', 'body diode'), ()),
    (
        swap_pads('Q1', 1, 3),
        Q1,
        'fail',
        ('Q1 gate (pad 1) is on SRC_EN, expected ID_N', 'With Q1 on, no path conducts from SRC_EN to GND'),
        ('circuit:pull:Q1.g',),
    ),
    (
        model('Q1'),
        Q1,
        'unverified',
        ("Q1 has no device model: declare board.device('Q1', nmos(...))",),
        ('circuit:pull:Q1.g', 'circuit:part-evidence:Q1', *EVIDENCE),
    ),
    (
        model('Q1', pmos(g=1, s=2, d=3, evidence=FIXTURE.EV_NFET)),
        Q1,
        'fail',
        ('Q1 is modelled as pmos; the contract needs nmos or npn',),
        (),
    ),
    (
        swap_pads('Q5', 2, 3),
        Q5,
        'fail',
        ('drain and source are exchanged', 'through the body diode (Q5 pad 2 -> pad 3)'),
        (),
    ),
    (swap_pads('Q5', 1, 3), Q5, 'fail', ('Q5 gate (pad 1) is on CAP_GATE, expected CAP_EN',), ()),
    (remove('Q5'), Q5, 'fail', ('Q5 is not fitted',), ()),
    (
        swap_pads('Q_BAT', 2, 3),
        HIGH,
        'fail',
        (
            'Q_BAT drain (pad 3) is on VSYS, expected BAT_SW',
            'exchanged',
            'With Q_BAT off, VSYS still conducts to BAT_SW',
        ),
        (),
    ),
    (
        swap_pads('Q_BAT', 1, 3),
        HIGH,
        'fail',
        ('gate and drain are exchanged', 'With Q_BAT on, no path conducts from VSYS to BAT_SW'),
        ('circuit:pull:Q_BAT.g',),
    ),
    (model('Q_BAT'), HIGH, 'unverified', ("board.device('Q_BAT', pmos(...))",), ('circuit:pull:Q_BAT.g', *EVIDENCE)),
    (
        rewire('Q_BAT_DRV.1', 'GND'),
        'circuit:open-drain-pulldown:Q_BAT_DRV',
        'fail',
        ('gate (pad 1) is on GND, expected 3V3',),
        (),
    ),
    # the back-to-back pair
    (
        swap_pads('Q3', 2, 3),
        PAIR,
        'fail',
        (
            'Q3 source (pad 2) is on VBUS_B, expected the common node CAP_MID',
            'With both off',
            'Direction VBUS_B to VBUS_A is blocked',
        ),
        (),
    ),
    (
        swap_pads('Q2', 2, 3),
        PAIR,
        'fail',
        (
            'Q2 source (pad 2) is on VBUS_A, expected the common node CAP_MID',
            'VBUS_B conducts to VBUS_A',
            'Direction VBUS_A to VBUS_B is blocked',
        ),
        (),
    ),
    (
        swap_pads('Q3', 1, 3),
        PAIR,
        'fail',
        (
            'Q3 gate (pad 1) is on VBUS_B, expected CAP_GATE',
            'With Q2 on, Q3 on, no path conducts from VBUS_A to VBUS_B',
        ),
        (),
    ),
    (
        rewire('Q2.1', 'CAP_EN'),
        PAIR,
        'fail',
        ('Q2 gate (pad 1) is on CAP_EN, expected CAP_GATE',),
        ('circuit:pull:Q2.g',),
    ),
    (model('Q2'), PAIR, 'unverified', ("board.device('Q2', nmos(...))",), ('circuit:pull:Q2.g', *EVIDENCE)),
    (
        model('Q3', nmos(g=1, s=2, d=3, evidence=FIXTURE.EV_PFET)),
        PAIR,
        'fail',
        ('Q3 is modelled as nmos; the contract needs pmos',),
        (),
    ),
    (
        strip_evidence('Q2'),
        PAIR,
        'unverified',
        ('Q2: the device model has no evidence: give the device evidence=Evidence(...)',),
        ('circuit:pull:Q2.g', *EVIDENCE),
    ),
    (
        rewire('U2.1', 'VBUS_B'),
        PAIR,
        'unverified',
        (
            "U2 is unmodelled and touches both sides (VBUS_A, VBUS_B): model it (board.device('U2', ic(...))) or name it in avoid=",
        ),
        EVIDENCE,
    ),
    # reverse polarity
    (
        swap_pads('Q4', 2, 3),
        Q4,
        'fail',
        (
            'Q4 drain (pad 3) is on VSYS, expected VIN',
            'exchanged',
            'VSYS still conducts to VIN through the body diode (Q4 pad 3 -> pad 2)',
        ),
        (PATH, BACKFEED),
    ),
    (remove('R4'), Q4, 'fail', ('No path conducts from RP_GATE to GND',), ()),
    (rewire('R5.2', 'VIN'), Q4, 'fail', ('VIN conducts to VSYS besides Q4: R5 (pad 2 -> 1, VSYS)',), (DIVIDER,)),
    (
        refit('Q4'),
        Q4,
        'unverified',
        ("Q4: no fitted part declared: state it with board.sourcing('Q4', manufacturer=..., mpn=...)",),
        (PATH, BACKFEED, *EVIDENCE),
    ),
    (model('Q4'), Q4, 'unverified', ("board.device('Q4', pmos(...))",), (PATH, BACKFEED, *EVIDENCE)),
    # diode, series element, clamp
    (
        swap_pads('D1', 1, 2),
        LED,
        'fail',
        (
            'D1 anode (pad 1) is on GND, expected LED_A; cathode (pad 2) is on LED_A, expected GND: anode and cathode are exchanged',
        ),
        (SERIES, *EVIDENCE),
    ),
    (model('D1'), LED, 'unverified', ("board.device('D1', diode(...))",), (SERIES, *EVIDENCE)),
    (set_value('R7', '10k'), SERIES, 'fail', ('LED_DRV to LED_A is 10000 ohm through R7, more than 470',), ()),
    (remove('R7'), SERIES, 'fail', ('No path conducts from LED_DRV to LED_A',), ()),
    (
        both(rewire('R2.1', 'LED_DRV'), rewire('R2.2', 'LED_A')),
        SERIES,
        'fail',
        ('LED_DRV conducts to LED_A besides R7: R2 (pad 1 -> 2, LED_A)',),
        ('circuit:pull:Q1.g',),
    ),
    (remove('U1'), SERIES, 'fail', ('U1 is not fitted',), ()),
    (strip_evidence('D1'), SERIES, 'unverified', ('D1: the device model has no evidence',), (LED, *EVIDENCE)),
    (
        swap_pads('U3', 1, 3),
        CLAMP,
        'fail',
        (
            'U3 has none of io1, io2 on DP: io1 (pad 1) is on GND; io2 (pad 2) is on DM',
            'U3 gnd (pad 3) is on DP, expected GND',
        ),
        (),
    ),
    (rewire('U3.2', 'GND'), CLAMP, 'fail', ('U3 has none of io1, io2 on DM',), ()),
    (rewire('U3.4', 'VBUS_A'), CLAMP, 'fail', ('U3 vbus (pad 4) is on VBUS_A, expected no connection',), ()),
    (
        model('U3'),
        CLAMP,
        'unverified',
        ("U3 has no device model: declare board.device('U3', ic(...)) (or diode(...), array(...))",),
        EVIDENCE,
    ),
    # resistor networks
    (remove('R1'), PULL, 'fail', ('No resistor-only connection between SRC_EN and 3V3',), ()),
    (set_value('R1', '1M'), PULL, 'fail', ('SRC_EN to 3V3 is 1e+06 ohm through R1, more than 47000',), ()),
    (set_value('R1', '1k'), PULL, 'fail', ('less than 4700',), ()),
    (remove('U2'), PULL, 'fail', ('U2 is not fitted',), ()),
    (remove('R_BAT_G'), 'circuit:pull:Q_BAT.g', 'fail', ('No resistor-only connection between BAT_GATE and VSYS',), ()),
    (
        set_value('R6', '10k'),
        DIVIDER,
        'fail',
        ('VSYS_SENSE is at 0.09091 of VSYS over GND (R5 over R6), expected 0.5 within 2.0%',),
        (),
    ),
    (remove('R5'), DIVIDER, 'fail', ('No resistor-only connection between VSYS and VSYS_SENSE',), ()),
    (remove('R6'), DIVIDER, 'fail', ('No resistor-only connection between VSYS_SENSE and GND',), ()),
    (
        set_value('R5', 'DNP'),
        DIVIDER,
        'unverified',
        ('R5: resistance is not known: state ohms= in its device model',),
        EVIDENCE,
    ),
    (
        set_value('R_AUX_BOT', '47k'),
        'circuit:divider:AUX_SENSE',
        'fail',
        ('AUX_SENSE is at 0.3197 of AUX_SW over GND',),
        (),
    ),
    # the bare primitives and the claim status
    (remove('Q4'), PATH, 'fail', ('No path conducts from VIN to VSYS',), (Q4,)),
    (
        swap_pads('Q4', 2, 3),
        BACKFEED,
        'fail',
        ('With Q4 off, VSYS still conducts to VIN through the body diode',),
        (Q4, PATH),
    ),
    (rewire('U5.4', 'IMU_CS'), 'circuit:pin-on:U5.scl', 'fail', ('U5 scl (pad 4) is on IMU_CS, expected IMU_SCL',), ()),
    (
        refit('U5', mpn='OTHER'),
        'circuit:pin-on:U5.scl',
        'unverified',
        ('re-review', 'evidence.also('),
        ('circuit:pin-on:U5.sdo', 'circuit:part-evidence:U5', *EVIDENCE),
    ),
    (
        strip_evidence('Q1', 'electrical'),
        'circuit:part-evidence:Q1',
        'unverified',
        (
            'Q1: fitted NFET-1 (C1001); evidence: datasheet: pinning and limits',
            'Not checked for NFET-1: electrical, mechanical',
        ),
        EVIDENCE,
    ),
    (remove('Q1'), 'circuit:part-evidence:Q1', 'fail', ('Q1 is not fitted',), (Q1, 'circuit:pull:Q1.g')),
]


class Fixture(unittest.TestCase):
    def test_the_fixture_passes_and_unmodelled_parts_elsewhere_leave_no_row_unverified(self):
        board = build()
        found = {row['id']: row for row in board.circuit_report()}
        open_ = {id: row['status'] for id, row in found.items() if row['status'] != 'pass'}
        self.assertEqual(
            open_,
            {'circuit:pin-on:U5.sdo': 'unverified', 'circuit:part-evidence:U5': 'unverified', BASELINE: 'unverified'},
        )
        self.assertEqual(len(found), 27)
        netlist = board.circuit.netlist()
        self.assertEqual(
            [ref for ref in netlist.parts if ref not in netlist.devices], ['U1', 'U2', 'J1', 'J2']
        )  # processor, load switch, connectors
        named = {u.get('ref') for row in found.values() for u in row['evidence'].get('unverified', ())}
        self.assertEqual(named, {'U5'})  # the only gaps are the sensor's open pads
        self.assertEqual(
            found[HIGH]['reason'],
            'With Q_BAT off, BAT_SW still conducts to VSYS through the body diode (Q_BAT pad 3 -> pad 2).',
        )
        self.assertEqual(
            (found[HIGH]['evidence']['checks'][-1]['what'], found[PAIR]['reason']), ('note', '11 checks hold')
        )

    def test_the_three_diagnostics(self):
        board = build()
        self.assertEqual(
            rows(board, swap_pads('Q1', 2, 3))[Q1]['reason'],
            'Q1 drain (pad 3) is on GND, expected SRC_EN; source (pad 2) is on SRC_EN, expected GND: drain and source are '
            'exchanged. With Q1 off, SRC_EN still conducts to GND through the body diode (Q1 pad 2 -> pad 3).',
        )
        check = rows(board, swap_pads('Q1', 2, 3))[Q1]['evidence']['checks'][2]
        self.assertEqual(
            {
                k: check[k]
                for k in (
                    'what',
                    'ref',
                    'role',
                    'word',
                    'pads',
                    'net',
                    'expected',
                    'found_on_expected',
                    'found_pads',
                    'status',
                )
            },
            dict(
                what='on_net',
                ref='Q1',
                role='d',
                word='drain',
                pads=['3'],
                net='GND',
                expected='SRC_EN',
                found_on_expected='s',
                found_pads=['2'],
                status='fail',
            ),
        )
        board.expect.bidirectional_isolation(
            devices=('Q2', 'Q3'), a='VBUS_A', b='VBUS_B', control='CAP_GATE', id='circuit:pair'
        )  # no bypass declared
        pair = rows(board, swap_pads('Q3', 2, 3))
        self.assertEqual(
            pair['circuit:pair']['reason'],
            'Q3 source (pad 2) is on VBUS_B, expected the common node CAP_MID; drain (pad 3) is on CAP_MID, expected VBUS_B: '
            'source and drain are exchanged. With both off, VBUS_A conducts to VBUS_B: Q2 body (pad 3 -> 2, CAP_MID), '
            'Q3 body (pad 3 -> 2, VBUS_B). Direction VBUS_B to VBUS_A is blocked.',
        )
        self.assertEqual(
            pair[PAIR]['reason'],
            pair['circuit:pair']['reason'].replace('VBUS_B: Q2 body', 'VBUS_B besides R9: Q2 body'),
        )
        found = rows(FIXTURE.build())
        self.assertEqual(
            (found['circuit:part-evidence:U5']['status'], found['circuit:part-evidence:U5']['reason']),
            (
                'unverified',
                f'U5: fitted IMU-V (C17496470); the model is claimed for it from IMU-16X data ({U5_GAP}). Open: pad map of pads '
                '2, 3. Not checked for IMU-V: electrical, mechanical. Affects: circuit:pin-on:U5.sdo',
            ),
        )
        self.assertEqual(found['circuit:pin-on:U5.sdo']['reason'], f'U5 pad 2: pad map open ({U5_GAP}).')
        self.assertEqual(found['circuit:pin-on:U5.scl']['status'], 'pass')  # pad 4 is not among the open ones
        self.assertEqual(
            (found[BASELINE]['status'], found[BASELINE]['evidence']['gaps']),
            (
                'unverified',
                [
                    dict(
                        ref='U5',
                        claim='pads',
                        reason=f'U5 pad 2: pad map open ({U5_GAP})',
                        affects=['circuit:pin-on:U5.sdo'],
                    ),
                    dict(
                        ref='U5',
                        claim='pads',
                        reason=f'U5 pads 2, 3: pad map open ({U5_GAP})',
                        affects=['circuit:part-evidence:U5'],
                    ),
                ],
            ),
        )

    def test_every_contract_and_every_check_is_mutated(self):
        base, flipped = rows(build()), defaultdict(set)
        for mutation, id, to, says, also in MATRIX:
            with self.subTest(id=id, says=says):
                flipped[base[id]['evidence']['contract']].update(
                    flips(self, build, mutation, id, to=to, says=says, also=also)
                )
        flipped['not_fitted'].update(
            flips(self, build, fit('R9'), 'circuit:not-fitted:R9', to='fail', says=('R9 is fitted',))
        )
        stage_1 = set(STAGE_1) & set(spec.CONTRACTS)
        self.assertEqual(set(flipped), stage_1)
        self.assertEqual(len(stage_1), 15)
        for name in sorted(stage_1):
            checks = max(
                (row['evidence']['checks'] for row in base.values() if row['evidence'].get('contract') == name), key=len
            )
            self.assertEqual(
                sorted(flipped[name]), [i for i, check in enumerate(checks) if check['what'] != 'note'], name
            )

    def test_flips_refuses_a_row_that_does_not_do_as_stated(self):
        for wrong in (dict(to='unverified'), dict(to='fail', says=('gate',)), dict(to='fail', also=(PULL,))):
            with self.assertRaises(AssertionError):
                flips(self, build, swap_pads('Q1', 2, 3), Q1, **wrong)
        with self.assertRaises(AssertionError):  # the row has to pass before
            flips(self, build, refit('U5', mpn='OTHER'), 'circuit:pin-on:U5.sdo', to='unverified')

    def test_evidence_states_board_netlist_fitted_part_expected_and_actual(self):
        board = build()
        netlist = board.circuit.netlist(variant='base')
        evidence = rows(board, variant='base')[Q1]['evidence']
        self.assertEqual(
            {k: evidence[k] for k in ('board', 'variant', 'netlist', 'contract', 'family', 'unverified')},
            dict(
                board='circuit_switch_fixture',
                variant='base',
                netlist=dict(stage='source', sha256=netlist.sha256),
                contract='open_drain_pulldown',
                family='switching',
                unverified=[],
            ),
        )
        self.assertRegex(evidence['source'], r'^circuit_switch_fixture\.py:\d+$')
        self.assertEqual(
            evidence['expected'],
            dict(device='Q1', control='ID_N', return_net='GND', active_when='high', output='SRC_EN'),
        )
        self.assertEqual(
            evidence['devices'],
            dict(
                Q1=dict(
                    value='NFET-1',
                    fitted=dict(manufacturer='Maker', mpn='NFET-1', lcsc='C1001', origin='source'),
                    model=dict(
                        kind='nmos', mpn='NFET-1', source='datasheet: pinning and limits', reviewed='fixture 2026-11-23'
                    ),
                    claims=dict(
                        pads='verified', electrical='verified', mechanical='Q1: mechanical not checked for NFET-1'
                    ),
                )
            ),
        )
        self.assertEqual(
            [c['what'] for c in evidence['checks']], ['kind', 'on_net', 'on_net', 'on_net', 'conducts', 'blocks']
        )
        self.assertEqual(
            evidence['checks'][4]['path'],
            [dict(ref='Q1', element='SW', pad_in='3', pad_out='2', node_out='GND', tags=[], maybe=False)],
        )
        swapped = rows(board, swap_pads('Q3', 2, 3))[PAIR]['evidence']
        self.assertEqual(
            (sorted(swapped['devices']), [s['ref'] for s in swapped['checks'][9]['path']]), (['Q2', 'Q3'], ['Q2', 'Q3'])
        )
        borrowed = rows(board)['circuit:pin-on:U5.sdo']['evidence']
        self.assertEqual(
            borrowed['devices']['U5']['model'],
            dict(kind='ic', mpn='IMU-V', source=U5_GAP, reviewed='fixture 2026-11-23'),
        )
        self.assertEqual(
            borrowed['unverified'],
            [dict(ref='U5', claim='pads', status='unverified', reason=f'U5 pad 2: pad map open ({U5_GAP})')],
        )
        divider = rows(board, set_value('R6', '10k'))[DIVIDER]['evidence']['checks']
        self.assertEqual(
            [(c['what'], c.get('ohms', c.get('value'))) for c in divider],
            [('resistance', 100000.0), ('resistance', 10000.0), ('ratio', 0.0909091)],
        )

    def test_borrowed_evidence_verifies_only_what_its_entry_checked(self):
        """A model whose evidence is for a sibling, claimed for the fitted part with also() and nothing checked for
        it, leaves every row resting on it unverified, not only the rows on pads listed as open."""
        board = build()
        device = board.circuit.netlist().devices['U5']
        borrowed = Evidence(
            'Maker',
            'IMU-16X',
            'LGA-4',
            source='datasheet rev 4',
            reviewed='fixture',
            checked=('pads', 'electrical', 'mechanical'),
        ).also('IMU-V', source='sibling data', reviewed='fixture', checked=(), lcsc=('C17496470',))
        found = rows(
            board,
            model('U5', ic({role: port(pads, 'input') for role, pads in device.roles.items()}, evidence=borrowed)),
        )
        named = {id: row for id, row in found.items() if 'U5' in id}
        self.assertEqual(
            {id: row['status'] for id, row in named.items()},
            {
                'circuit:pin-on:U5.scl': 'unverified',
                'circuit:pin-on:U5.sdo': 'unverified',
                'circuit:part-evidence:U5': 'unverified',
            },
        )
        self.assertEqual(found['circuit:pin-on:U5.scl']['reason'], 'U5: pads not checked for IMU-V.')
        self.assertEqual(
            found[BASELINE]['evidence']['gaps'],
            [
                dict(
                    ref='U5',
                    claim='pads',
                    reason='U5: pads not checked for IMU-V',
                    affects=['circuit:pin-on:U5.scl', 'circuit:pin-on:U5.sdo', 'circuit:part-evidence:U5'],
                )
            ],
        )

    def test_a_failed_row_stays_failed_whatever_the_evidence(self):
        row = rows(build(), both(swap_pads('Q1', 2, 3), refit('Q1', mpn='OTHER')))[Q1]
        self.assertEqual(
            (row['status'], 'exchanged' in row['reason'], row['evidence']['unverified'][0]['ref']), ('fail', True, 'Q1')
        )

    def test_population_variants_and_the_worst_row(self):
        board = build()
        self.assertEqual(
            rows(board, variant='service')['circuit:not-fitted:R9']['evidence']['checks'][0]['skipped'],
            'not asked of variant service',
        )
        board.expect.bidirectional_isolation(
            devices=('Q2', 'Q3'), a='VBUS_A', b='VBUS_B', control='CAP_GATE', id='circuit:isolation:no-bypass'
        )
        board.expect.not_fitted('R9', id='circuit:not-fitted:ever')
        found = {row['id']: row for row in board.circuit_report()}
        self.assertEqual(
            {
                id: (found[id]['status'], found[id]['evidence']['variant'])
                for id in (PAIR, 'circuit:isolation:no-bypass', 'circuit:not-fitted:ever')
            },
            {
                PAIR: ('pass', 'base'),
                'circuit:isolation:no-bypass': ('fail', 'service'),
                'circuit:not-fitted:ever': ('fail', 'service'),
            },
        )
        self.assertIn(
            'With both off, VBUS_A conducts to VBUS_B: R9 (pad 1 -> 2, VBUS_B)',
            found['circuit:isolation:no-bypass']['reason'],
        )
        self.assertEqual(
            {row['id']: row['status'] for row in circuit.findings(board, variant='base')}[
                'circuit:isolation:no-bypass'
            ],
            'pass',
        )
        self.assertEqual(
            rows(board, dnp=('R9',), variant='service')['circuit:not-fitted:ever']['status'], 'pass'
        )  # DNP on this board instance


class Authoring(unittest.TestCase):
    def board(self):
        b = Board('authoring', 30, 30, 2, root='.')
        n = {k: b.net(k) for k in ('3V3', 'GND', 'CTRL', 'OUT')}
        b.add(FIXTURE.NFET, 'Q1', At(5, 5), 'm').pins(**{'1': n['CTRL'], '2': n['GND'], '3': n['OUT']})
        b.add(FIXTURE.R('10k'), 'R1', At(10, 5), 'm').pins(**{'1': n['3V3'], '2': n['OUT']})
        b.part('D1', 'LED', 'X:D', {'A': Pin('1'), 'K': Pin('2')}, At(15, 5), 'm').pins(A=n['OUT'], K=n['GND'])
        b.part('R2', '1k', 'X:R', {'1': Pin('1'), '2': Pin('2')}, At(20, 5), 'm').pins(
            **{'1': n['CTRL'], '2': n['GND']}
        )
        b.sourcing('Q1', manufacturer='Maker', mpn='NFET-1')
        return b, n

    def test_a_declaration_is_a_checked_requirement_with_its_parameters(self):
        b, n = self.board()
        self.assertEqual(
            b.expect.open_drain_pulldown('Q1', n['CTRL'], output=n['OUT'], return_net=n['GND']),
            'circuit:open-drain-pulldown:Q1',
        )
        self.assertEqual(
            b.intent['requirements'],
            [
                dict(
                    id=BASELINE,
                    cls=Unknown,
                    text='Device models reviewed for the parts fitted, as far as circuit checks rest on them',
                    check='netlist',
                ),
                dict(id='circuit:open-drain-pulldown:Q1', cls=Hard, text='Q1: open drain pulldown', check='netlist'),
            ],
        )
        (item,) = b.intent['circuit_contracts']
        self.assertEqual(
            {k: item[k] for k in ('id', 'contract', 'params')},
            dict(
                id='circuit:open-drain-pulldown:Q1',
                contract='open_drain_pulldown',
                params=dict(device='Q1', control='CTRL', return_net='GND', active_when='high', output='OUT'),
            ),
        )
        self.assertRegex(item['source'], r'^test_circuit_contracts\.py:\d+$')
        self.assertEqual(
            b.expect.pull('Q1.g', to='GND', max_ohm=10e3, cls=Unknown, reason='off until driven'), 'circuit:pull:Q1.g'
        )
        self.assertEqual(
            b.intent['requirements'][-1],
            dict(id='circuit:pull:Q1.g', cls=Unknown, text='Q1.g: pull: off until driven', check='netlist'),
        )
        self.assertEqual(b.expect.part_evidence('Q1'), 'circuit:part-evidence:Q1')  # Unknown unless stated
        self.assertEqual(
            b.expect.divider(top='3V3', tap=n['OUT'], bottom='GND', ratio=0.5, id='circuit:divider:mine'),
            'circuit:divider:mine',
        )
        self.assertEqual(b.expect.path('OUT', 'GND', on=('Q1',), only='Q1'), 'circuit:path:OUT+GND')
        self.assertEqual(
            [(r['id'], r['cls']) for r in b.intent['requirements'][3:]],
            [('circuit:part-evidence:Q1', Unknown), ('circuit:divider:mine', Hard), ('circuit:path:OUT+GND', Hard)],
        )
        self.assertEqual(sum(r['id'] == BASELINE for r in b.intent['requirements']), 1)
        self.assertEqual(
            b.intent['circuit_contracts'][-1]['params'],
            dict(a='OUT', b='GND', on=['Q1'], off=(), through=(), avoid=(), directed=True, only=['Q1'], max_ohm=None),
        )
        self.assertEqual({row['id']: row['status'] for row in b.circuit_report()}['circuit:path:OUT+GND'], 'pass')

    def test_names_are_validated_when_the_contract_is_declared(self):
        b, n = self.board()
        e = b.expect
        for wrong, said in (
            (lambda: e.open_drain_pulldown('Q9', 'CTRL', output='OUT', return_net='GND'), 'unknown part: Q9'),
            (lambda: e.open_drain_pulldown('Q1', 'NOPE', output='OUT', return_net='GND'), 'unknown net NOPE'),
            (lambda: e.pull('Q1', to='GND'), 'needs REF.ROLE or REF.PAD, got Q1'),
            (lambda: e.pull('Q7.g', to='GND'), 'unknown part: Q7'),
            (lambda: e.open_drain_pulldown('Q1', 'CTRL', output='OUT'), 'open_drain_pulldown needs return_net'),
            (
                lambda: e.open_drain_pulldown('Q1', 'CTRL', output='OUT', return_net='GND', active_when='up'),
                'active_when is one of high, low',
            ),
            (
                lambda: e.open_drain_pulldown('Q1', 'CTRL', device='Q1', output='OUT', return_net='GND'),
                'open_drain_pulldown takes',
            ),
            (lambda: e.pull('Q1.g', to='GND', ohms=5), 'pull takes pin, to, min_ohm, max_ohm'),
            (lambda: e.part_evidence('Q1', claims=('pinout',)), 'claims is one of pads, electrical, mechanical'),
            (lambda: b.device('Q9', resistor()), 'unknown part: Q9'),
            (
                lambda: b.device('R2', nmos(g=1, s=2, d=3)),
                'Device for R2: needs a part of the board with the pads 1, 2, 3',
            ),
        ):
            with self.assertRaisesRegex(DesignError, said):
                wrong()
        with self.assertRaisesRegex(AttributeError, 'No circuit contract pull_up; registered: .*pull'):
            e.pull_up
        with self.assertRaisesRegex(AttributeError, 'board.circuit has no method no_such_method'):
            b.circuit.no_such_method
        e.pull('Q1.g', to='GND')
        with self.assertRaisesRegex(DesignError, 'unique requirement id'):
            e.pull('Q1.g', to='GND', max_ohm=1e3)
        self.assertEqual(
            b.intent.get('circuit_contracts'),
            [
                dict(
                    id='circuit:pull:Q1.g',
                    contract='pull',
                    source=b.intent['circuit_contracts'][0]['source'],
                    params=dict(pin='Q1.g', to='GND', min_ohm=None, max_ohm=None),
                )
            ],
        )

    def test_devices_declared_on_the_board_and_rails_named_by_contracts(self):
        b, n = self.board()
        led = diode(a=1, k=2, style='led', evidence=FIXTURE.EV_LED)
        self.assertIs(b.device('D1', led), b)
        b.device(('R2',), resistor(tol=0.01)).device(lambda c: c.footprint == 'X:R', resistor(tol=0.05))
        self.assertEqual((b.circuit.devices['D1'], b.circuit.devices['R2'].props), (led, dict(tol=0.05)))
        self.assertEqual(b.circuit.netlist().rails, {})  # nothing declares a rail yet
        self.assertEqual(
            ('circuit_devices' in b.to_dict()['design_intent'], b.circuit.declared), (False, False)
        )  # devices alone serialise nothing
        b.expect.open_drain_pulldown('Q1', 'CTRL', output='OUT', return_net='GND')
        b.expect.high_side_switch(
            'Q1', 'CTRL', supply='3V3', output='OUT', active_when='high', id='circuit:as-a-follower'
        )
        netlist = b.circuit.netlist()
        self.assertEqual(
            (netlist.rails, sorted(netlist.devices)), ({'GND': 'ground', '3V3': 'supply'}, ['D1', 'Q1', 'R1', 'R2'])
        )
        intent = b.to_dict()['design_intent']
        self.assertEqual(
            (sorted(intent['circuit_devices']), intent['circuit_netlist']),
            (['D1', 'Q1', 'R1', 'R2'], dict(rails={'3V3': 'supply', 'GND': 'ground'}, variants=[])),
        )
        b.expect.pull('Q1.g', to='GND', id='circuit:late')  # after serialising: an overlay may still add
        self.assertEqual(
            [row['id'] for row in b.circuit_report()][:3],
            ['circuit:open-drain-pulldown:Q1', 'circuit:as-a-follower', 'circuit:late'],
        )
        b.circuit.rail('3V3', 'ground')
        self.assertEqual(b.circuit.netlist().rails['3V3'], 'ground')  # named both ways: a ground

    def test_component_declarations_carry_the_instance_name(self):
        ids = [item['id'] for item in build().intent['circuit_contracts']][:8]
        self.assertEqual(
            ids,
            [
                f'circuit:{contract}:{subject}'
                for name in ('BAT', 'AUX')
                for contract, subject in (
                    ('high-side-switch', f'Q_{name}'),
                    ('open-drain-pulldown', f'Q_{name}_DRV'),
                    ('pull', f'Q_{name}.g'),
                    ('divider', f'{name}_SENSE'),
                )
            ],
        )
        board = build()
        first, other = (board.intent['circuit_contracts'][i]['params'] for i in (0, 4))
        self.assertEqual(
            first, dict(device='Q_BAT', control='BAT_GATE', supply='VSYS', output='BAT_SW', active_when='low')
        )  # local names -> board names
        self.assertEqual((other['device'], other['supply'], other['output']), ('Q_AUX', 'VIN', 'AUX_SW'))
        self.assertEqual(
            board.intent['circuit_contracts'][2]['params']['to'], 'VSYS'
        )  # a terminal is the net it is connected to
        self.assertRegex(board.intent['circuit_contracts'][0]['source'], r'^circuit_switch_fixture\.py:\d+$')
        self.assertEqual(
            (board.circuit.netlist().rails['VSYS'], board.circuit.netlist().rails['VIN']), ('supply', 'supply')
        )
        bat = board._components()[0]
        bat.device('R_G', resistor(tol=0.01)).device(lambda c: c.value == '100k', resistor(tol=0.02))
        self.assertEqual(
            {ref: d.props['tol'] for ref, d in board.circuit.devices.items() if 'tol' in d.props},
            dict(R_BAT_G=0.01, R_BAT_TOP=0.02, R_BAT_BOT=0.02),
        )  # the predicate sees this instance only
        self.assertEqual(
            bat.expect.pin_on('Q.1.g', 'GATE', id='circuit:member'), 'circuit:member'
        )  # PART.MEMBER.role of an array
        self.assertEqual(board.intent['circuit_contracts'][-1]['params'], dict(pin='Q_BAT.1.g', net='BAT_GATE'))
        for wrong, said in (
            (lambda: bat.expect.pull('X.g', to='bat'), 'BAT: no part X'),
            (lambda: bat.expect.pull('Q.g', to='VSYS'), 'no connected terminal or inner net: VSYS'),
            (lambda: bat.device('Q9', resistor()), 'BAT: no part Q9'),
        ):
            with self.assertRaisesRegex(DesignError, said):
                wrong()


class Primitives(unittest.TestCase):
    """What contracts needed of the graph beyond package 1.2."""

    def graph(self, **more):
        parts = dict(
            Q1=P('N', {1: 'G', 2: 'GND', 3: 'OUT'}, 'NFET'),
            Q2=P('N', {1: 'G', 2: 'MID', 3: 'A'}, 'NFET'),
            Q3=P('N', {1: 'G', 2: 'MID', 3: None}, 'NFET'),
            R1=part('10k', {1: 'OUT', 2: '3V3'}),
            R2=part('10k', {1: 'OUT', 2: '3V3'}),
            R3=part('1k', {1: 'G', 2: 'GND'}, populated=False),
            U3=P('ESD', {1: 'DP', 2: 'DM', 3: 'GND'}, 'ESD'),
            **more,
        )
        fet = nmos(g=1, s=2, d=3, evidence=ev('NFET'))
        return Graph(
            Netlist(
                't',
                parts,
                rails={'GND': 'ground', '3V3': 'supply'},
                devices=dict(
                    Q1=fet,
                    Q2=fet,
                    Q3=fet,
                    R1=resistor(),
                    R2=resistor(),
                    R3=resistor(),
                    U3=ic(
                        dict(io1=port(1, 'analog'), io2=port(2, 'analog'), gnd=port(3, 'ground')), evidence=ev('ESD')
                    ),
                ),
            )
        )

    def test_on_net_takes_no_net_and_a_label(self):
        g = self.graph()
        self.assertEqual(
            (g.on_net('Q3', 'd', None)['status'], g.on_net('Q1', 'd', None)['reason']),
            ('pass', 'Q1 drain (pad 3) is on OUT, expected no connection'),
        )
        check = g.on_net('Q1', 's', 'MID', label='the common node')
        self.assertEqual(
            (check['label'], check['reason']),
            ('the common node', 'Q1 source (pad 2) is on GND, expected the common node MID'),
        )
        self.assertEqual(g.on_net('Q3', 'd', 'A')['reason'], 'Q3 drain (pad 3) is not connected, expected A')

    def test_among_meet_and_unfitted(self):
        g = self.graph()
        self.assertEqual(
            (g.among('U3', ('io1', 'io2'), 'DM')['role'], g.among('U3', ('io1', 'io2'), 'DM')['status']),
            ('io2', 'pass'),
        )
        self.assertEqual(
            g.among('U3', ('io1', 'io2'), 'GND'),
            dict(
                what='among',
                ref='U3',
                roles=['io1', 'io2'],
                expected='GND',
                status='fail',
                reason='U3 has none of io1, io2 on GND: io1 (pad 1) is on DP; io2 (pad 2) is on DM',
            ),
        )
        self.assertEqual(
            g.among('U3', ('gnd',), 'DP')['reason'], 'U3 gnd (pad 3) is on GND, expected DP; io1 (pad 1) is on DP'
        )  # one role: its on_net
        self.assertEqual(
            [(c['ref'], c['expected'], c['status']) for c in g.meet(['Q2.s', 'Q3.s'], apart=('A', 'B'))],
            [('Q2', 'MID', 'pass'), ('Q3', 'MID', 'pass')],
        )
        self.assertEqual(
            [(c['expected'], c['status']) for c in g.meet(['Q2.d', 'Q1.d'], apart=('A',))],
            [('OUT', 'fail'), ('OUT', 'pass')],
        )  # the first outside `apart`
        (lost,) = g.meet(['Q2.d', 'Q3.d'], apart=('A',))
        self.assertEqual(
            (lost['status'], lost['reason']),
            (
                'fail',
                'Q2.d and Q3.d share no node apart from A: Q2 drain (pad 3) is on A; Q3 drain (pad 3) is not connected',
            ),
        )
        self.assertEqual(
            [c['reason'] for c in self.graph(X1=P('?', {1: 'A', 2: 'B'})).meet(['X1.a', 'X1.b'])],
            ['X1 has no device model'] * 2,
        )
        self.assertEqual(
            [(c['status'], c.get('reason')) for c in (g.unfitted('R3'), g.unfitted('R1'), g.unfitted('R9'))],
            [('pass', None), ('fail', 'R1 is fitted'), ('fail', 'R9 is not a part of the board')],
        )

    def test_resistance_within_bounds(self):
        g = self.graph()
        self.assertEqual(
            g.resistance('OUT', '3V3', min_ohm=1e3, max_ohm=10e3),
            dict(
                what='resistance',
                a='OUT',
                b='3V3',
                min_ohm=1e3,
                max_ohm=10e3,
                parts=['R1', 'R2'],
                ohms=5000.0,
                status='pass',
            ),
        )
        self.assertEqual(
            g.resistance('OUT', '3V3', max_ohm=4.7e3)['reason'], 'OUT to 3V3 is 5000 ohm through R1, R2, more than 4700'
        )
        self.assertEqual(
            g.resistance('OUT', '3V3', min_ohm=10e3)['reason'], 'OUT to 3V3 is 5000 ohm through R1, R2, less than 10000'
        )
        self.assertEqual(g.resistance('OUT', 'OUT', min_ohm=1)['reason'], 'OUT to OUT is 0 ohm, less than 1')


class Branches(unittest.TestCase):
    """Forms of the Stage-1 contracts the fixture does not use, on hand-built netlists."""

    RAILS = {'GND': 'ground', 'VCC': 'supply'}

    def test_bipolar_and_p_type_switches(self):
        npn, pnp = bjt(b=1, e=2, c=3, evidence=ev('NPN')), bjt('pnp', b=1, e=2, c=3, evidence=ev('PNP'))
        low = Netlist(
            't', dict(T1=P('npn', {1: 'B', 2: 'GND', 3: 'OUT'}, 'NPN')), rails=self.RAILS, devices=dict(T1=npn)
        )
        row = run('open_drain_pulldown', low, device='T1', control='B', output='OUT', return_net='GND')
        self.assertEqual(
            (row['status'], [c.get('role') for c in row['evidence']['checks'][1:4]]), ('pass', ['b', 'c', 'e'])
        )
        swapped = run(
            'open_drain_pulldown', swap_pads('T1', 2, 3)(low), device='T1', control='B', output='OUT', return_net='GND'
        )
        self.assertIn('collector and emitter are exchanged', swapped['reason'])
        high = Netlist(
            't', dict(T2=P('pnp', {1: 'B', 2: 'VCC', 3: 'LOAD'}, 'PNP')), rails=self.RAILS, devices=dict(T2=pnp)
        )
        row = run('high_side_switch', high, device='T2', control='B', supply='VCC', output='LOAD')
        self.assertEqual((row['status'], row['reason']), ('pass', '6 checks hold'))  # no body diode: no note
        self.assertIn(
            'T2 is modelled as pnp; the contract needs nmos or npn',
            run('high_side_switch', high, device='T2', control='B', supply='VCC', output='LOAD', active_when='high')[
                'reason'
            ],
        )
        follower = Netlist(
            't', dict(T2=P('pnp', {1: 'B', 2: 'OUT', 3: 'GND'}, 'PNP')), rails=self.RAILS, devices=dict(T2=pnp)
        )
        self.assertEqual(
            run(
                'open_drain_pulldown',
                follower,
                device='T2',
                control='B',
                output='OUT',
                return_net='GND',
                active_when='low',
            )['status'],
            'pass',
        )

    def test_pair_with_common_drains_and_a_wrong_count(self):
        fet = nmos(g=1, s=2, d=3, evidence=ev('NFET'))
        pair = Netlist(
            't',
            dict(Q1=P('N', {1: 'G', 2: 'A', 3: 'MID'}, 'NFET'), Q2=P('N', {1: 'G', 2: 'B', 3: 'MID'}, 'NFET')),
            rails=self.RAILS,
            devices=dict(Q1=fet, Q2=fet),
        )
        params = dict(a='A', b='B', control='G', avoid=())
        self.assertEqual(
            run('bidirectional_isolation', pair, devices=['Q1', 'Q2'], common='drain', **params)['status'], 'pass'
        )
        self.assertEqual(
            run('bidirectional_isolation', pair, devices=['Q1', 'Q2'], common='source', **params)[
                'reason'
            ],  # the sources are the outer ends
            'Q1.s and Q2.s share no node apart from A, B: Q1 source (pad 2) is on A; Q2 source (pad 2) is on B. '
            'Q1 drain (pad 3) is on MID, expected A; source (pad 2) is on A. Q2 drain (pad 3) is on MID, expected B; source (pad 2) is on B.',
        )
        self.assertEqual(
            run('bidirectional_isolation', pair, devices=['Q1'], common='drain', **params)['reason'],
            'The contract takes two devices, the one on a and the one on b.',
        )

    def test_series_diode_against_reverse_polarity(self):
        d = diode(a=1, k=2, style='schottky', evidence=ev('SS14'))
        n = Netlist('t', dict(D1=P('SS14', {1: 'VIN', 2: 'VSYS'}, 'SS14')), rails=self.RAILS, devices=dict(D1=d))
        params = dict(device='D1', input='VIN', output='VSYS', return_net='GND', avoid=())
        row = run('reverse_polarity', n, **params)
        self.assertEqual(
            (row['status'], [c['what'] for c in row['evidence']['checks']]),
            ('pass', ['kind', 'on_net', 'on_net', 'cut', 'blocks']),
        )
        back = run('reverse_polarity', swap_pads('D1', 1, 2)(n), **params)
        self.assertEqual(
            back['reason'],
            'D1 anode (pad 1) is on VSYS, expected VIN; cathode (pad 2) is on VIN, expected VSYS: anode and cathode are exchanged. '
            'With D1 off, no path conducts from VIN to VSYS. With D1 off, VSYS conducts to VIN: D1 (pad 1 -> 2, VIN).',
        )
        n.parts['R9'], n.devices['R9'] = part('0R', {1: 'VIN', 2: 'VSYS'}), resistor()
        self.assertIn('VIN conducts to VSYS besides D1: R9', run('reverse_polarity', n, **params)['reason'])
        self.assertEqual(
            run('reverse_polarity', n, **dict(params, avoid=['R9']))['status'], 'pass'
        )  # a declared second path

    def test_clamps_made_of_diodes(self):
        tvs = diode(a=1, k=2, style='tvs', bidirectional=True)
        one = Netlist('t', dict(D1=P('TVS', {1: 'GND', 2: 'LINE'})), rails=self.RAILS, devices=dict(D1=tvs))
        for netlist in (one, swap_pads('D1', 1, 2)(one)):  # symmetric: either way round
            self.assertEqual(
                run('clamp', netlist, device='D1', lines=['LINE'], return_net='GND', rail=None)['status'], 'pass'
            )
        self.assertIn(
            'D1 has none of a, k on OTHER',
            run('clamp', one, device='D1', lines=['OTHER'], return_net='GND', rail=None)['reason'],
        )
        pair = array(diode(a=3, k=1), diode(a=3, k=2), evidence=ev('DUAL'))
        two = Netlist(
            't', dict(D2=P('DUAL', {1: 'DP', 2: 'DM', 3: 'GND'}, 'DUAL')), rails=self.RAILS, devices=dict(D2=pair)
        )
        row = run('clamp', two, device='D2', lines=['DP', 'DM'], return_net='GND', rail=None)
        self.assertEqual(
            (row['status'], [c.get('role') for c in row['evidence']['checks']]),
            ('pass', [None, '1.k', '2.k', '1.a', '2.a']),
        )
        self.assertIn(
            'D2 1.a (pad 3) is on DM, expected GND; 2.k (pad 2) is on GND',
            run('clamp', swap_pads('D2', 2, 3)(two), device='D2', lines=['DP', 'DM'], return_net='GND', rail=None)[
                'reason'
            ],
        )
        supplied = ic(dict(io=port(1, 'analog'), gnd=port(2, 'ground'), vcc=port(3, 'supply')), evidence=ev('ESD'))
        esd = Netlist(
            't', dict(U1=P('ESD', {1: 'LINE', 2: 'GND', 3: 'VCC'}, 'ESD')), rails=self.RAILS, devices=dict(U1=supplied)
        )
        self.assertEqual(run('clamp', esd, device='U1', lines=['LINE'], return_net='GND', rail='VCC')['status'], 'pass')
        self.assertIn(
            'U1 vcc (pad 3) is on VCC, expected no connection',
            run('clamp', esd, device='U1', lines=['LINE'], return_net='GND', rail=None)['reason'],
        )

    def test_bare_paths_with_states_and_bounds(self):
        fet = nmos(g=1, s=2, d=3, evidence=ev('NFET'))
        n = Netlist(
            't',
            dict(
                Q1=P('N', {1: 'G', 2: 'GND', 3: 'OUT'}, 'NFET'),
                R1=part('33R', {1: 'IN', 2: 'OUT'}),
                D1=P('Z', {1: 'GND', 2: 'IN'}, 'ZD'),
            ),
            rails=self.RAILS,
            devices=dict(Q1=fet, R1=resistor(), D1=diode(a=1, k=2, style='zener', evidence=ev('ZD'))),
        )
        query = dict(a='IN', b='GND', on=(), off=(), through=(), avoid=(), directed=True)
        self.assertEqual(
            [
                run('path', n, **dict(query, **more), only=None, max_ohm=None)['status']
                for more in (dict(on=['Q1']), dict(off=['Q1']), {})
            ],
            ['pass', 'fail', 'fail'],
        )
        self.assertEqual(
            run('path', n, **dict(query, on=['Q1']), only=None, max_ohm=10)['reason'],
            'IN reaches GND through 33 ohm at least, more than 10.',
        )
        self.assertEqual(
            [run('no_path', n, **dict(query, off=['Q1']), breakdown=flag)['status'] for flag in (False, True)],
            ['pass', 'fail'],
        )
        self.assertEqual(
            run('no_path', n, **dict(query, a='GND', b='IN', directed=False, off=['Q1']), breakdown=False)['reason'],
            'With Q1 off, GND conducts to IN: D1 (pad 1 -> 2, IN).',
        )

    def test_back_feed_across_rails(self):
        # 5V -> D1 -> VBUS_F -> R1 -> VBUS: a path never passes through a rail, so the plain check between the
        # outer rails passes; via_rails=True crosses VBUS_F and finds it. Ground is never crossed: 5V -> R2 -> GND
        # -> D2 -> VBUS (a clamp's forward direction) is no back-feed path.
        def netlist(d1):
            return Netlist(
                't',
                dict(
                    D1=P('D', d1, 'D'),
                    R1=part('0R', {1: 'VBUS_F', 2: 'VBUS'}),
                    R2=part('10k', {1: '5V', 2: 'GND'}),
                    D2=P('D', {1: 'GND', 2: 'VBUS'}, 'D'),
                ),
                rails={'GND': 'ground', 'VBUS': 'supply', 'VBUS_F': 'supply', '5V': 'supply'},
                devices=dict(
                    D1=diode(a=1, k=2, evidence=ev('D')),
                    D2=diode(a=1, k=2, evidence=ev('D')),
                    R1=resistor(),
                    R2=resistor(),
                ),  # fmt: skip
            )

        query = dict(a='5V', b='VBUS', on=(), off=(), through=(), avoid=(), directed=True, breakdown=False)
        forward, reverse = netlist({1: '5V', 2: 'VBUS_F'}), netlist({1: 'VBUS_F', 2: '5V'})
        self.assertEqual(run('no_path', forward, **query)['status'], 'pass')  # the limit of a plain path check
        row = run('no_path', forward, **query, via_rails=True)
        self.assertEqual(row['status'], 'fail')
        self.assertIn('5V conducts to VBUS: D1 (pad 1 -> 2, VBUS_F), R1', row['reason'])
        self.assertEqual(run('no_path', reverse, **query, via_rails=True)['status'], 'pass')

    def test_a_parameter_added_later_is_not_stored_unless_given(self):
        b = build()
        before = [dict(item['params']) for item in b.intent['circuit_contracts'] if item['contract'] == 'no_path']
        self.assertTrue(before and all('via_rails' not in params for params in before))
        b.expect.no_path('VIN', 'GND', via_rails=True, id='circuit:t-via')
        item = next(i for i in b.intent['circuit_contracts'] if i['id'] == 'circuit:t-via')
        self.assertIs(item['params']['via_rails'], True)

    def test_a_contract_this_pcbdc_does_not_know_is_unverified(self):
        row = run('flux_capacitor', Netlist('t', {}), device='Q1')
        self.assertEqual(
            (row['status'], row['reason'], row['evidence']['expected']),
            ('unverified', 'Contract flux_capacitor is not registered in this PCBDC.', dict(device='Q1')),
        )


if __name__ == '__main__':
    unittest.main()
