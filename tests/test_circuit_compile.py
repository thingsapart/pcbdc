# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Circuit rows through compilation, pin swaps, routed wiring and the report (pcbdc/circuit: __init__, netlist,
report, __main__ and the hooks in the compiler; docs/circuit/internals.md 2, 5, 12, 13)."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import annotations, circuit, pin_plan
from pcbdc.board import At, DesignError, Pin
from pcbdc.circuit import Graph, Netlist, report, resistor
from pcbdc.circuit import spec as plugins
from pcbdc.circuit.__main__ import main
from pcbdc.circuit.contracts import BASELINE
from pcbdc.circuit.graph import part
from pcbdc.circuit.spec import Spec
from pcbdc.circuit.testing import flips, swap_pads
from pcbdc.compiler import compile_design
from pcbdc.project import Project

ROOT = Path(__file__).parent
PROJECT = Project.open(ROOT / 'project')
FIXTURE = PROJECT.module('circuit_switch_fixture')
NAME = 'circuit_switch_fixture'
Q1, PAIR = 'circuit:open-drain-pulldown:Q1', 'circuit:bidirectional-isolation:Q2+Q3'
MODELS = {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tempfile.gettempdir())}


def compiled(name=NAME, **build_args):
    with mock.patch.dict(os.environ, MODELS):
        return compile_design(name, build_args, project=PROJECT.root)[0]


def swap(data, ref, a, b):
    """Exchange the nets of two pads of a compiled design, as a routing run's pin swap does."""
    c = next(c for c in data['components'] if c['reference'] == ref)
    pads = {data['pads'][i]['number']: i for i in range(c['first_pad'], c['first_pad'] + c['pad_count'])}
    return pin_plan.apply(data, {pads[a]: pads[b], pads[b]: pads[a]})


def plain(rows):
    """Rows as JSON holds them, without the stage of the netlist they were evaluated on."""
    rows = json.loads(json.dumps(rows))
    for row in rows:
        row['evidence']['netlist'].pop('stage')
    return rows


def routed():
    """(board with the overlay applied, design compiled before any declaration and pin-swapped since)."""
    return FIXTURE.declare(FIXTURE.build(declared=False)), swap(compiled(declared=False), 'Q3', '2', '3')


class Compile(unittest.TestCase):
    def test_rows_are_recorded_and_equal_the_rows_of_the_source(self):
        data, board = compiled(), FIXTURE.build()
        intent = json.loads(data['intent_json'])
        recorded = [row for row in intent['annotation_findings'] if row['id'].startswith('circuit:')]
        self.assertEqual(
            [row['id'] for row in recorded],
            [r['id'] for r in intent['requirements'] if r['id'].startswith('circuit:') and r['id'] != BASELINE]
            + [BASELINE],
        )
        self.assertEqual({r['check'] for r in intent['requirements'] if r['id'].startswith('circuit:')}, {'netlist'})
        self.assertEqual(
            (sorted(k for k in intent if k.startswith('circuit')), sorted(intent['circuit_netlist'])),
            (['circuit_contracts', 'circuit_devices', 'circuit_netlist'], ['rails', 'variants']),
        )
        source = board.circuit_report()
        self.assertEqual(json.loads(json.dumps(source)), recorded)  # compilation records the source rows
        again = circuit.findings(data)  # from the serialised design alone
        self.assertEqual({row['evidence']['netlist']['stage'] for row in again}, {'compiled'})
        self.assertEqual(plain(again), plain(source))
        self.assertEqual(Netlist.from_design(data, variant='base').sha256, board.circuit.netlist(variant='base').sha256)
        self.assertEqual(
            flips(self, lambda: data, swap_pads('Q1', 2, 3), Q1, to='fail', says=('exchanged', 'body diode')), [2, 3, 5]
        )  # mutations serve compiled designs
        self.assertEqual(flips(self, lambda: data, swap_pads('R9', 1, 2), PAIR, to='pass', variant='service'), [])
        self.assertEqual(board.to_dict()['design_intent']['circuit_netlist'], intent['circuit_netlist'])

    def test_pin_swaps_refresh_the_rows(self):
        data = compiled()
        before = data['semantic_hash']
        swap(data, 'Q1', '2', '3')
        rows = {row['id']: row for row in json.loads(data['intent_json'])['annotation_findings']}
        self.assertEqual((rows[Q1]['status'], rows[Q1]['evidence']['netlist']['stage']), ('fail', 'swapped'))
        for word in ('drain', 'pad 3', 'exchanged', 'body diode'):
            self.assertIn(word, rows[Q1]['reason'])
        self.assertEqual((rows[PAIR]['status'], rows[PAIR]['evidence']['netlist']['stage']), ('pass', 'swapped'))
        self.assertEqual(rows[Q1], {row['id']: row for row in circuit.findings(data)}[Q1])
        self.assertNotEqual(data['semantic_hash'], before)
        hard = {r['id'] for r in json.loads(data['intent_json'])['requirements'] if r['cls'] == 'hard'}
        self.assertEqual(
            [id for id, row in rows.items() if id in hard and row['status'] != 'pass'], [Q1]
        )  # what check.py lists as blocking

    def test_rows_follow_swaps_within_declared_groups(self):
        pull, scl = 'circuit:pull:U2.3', 'circuit:pin-on:U5.scl'

        def swapped(grouped):
            data = compiled()
            if grouped:  # the board declares U2.3/U2.4 and U5's CS/SCL pads interchangeable
                intent = json.loads(data['intent_json'])
                intent.setdefault('placement_guidance', {})['pin_swap_groups'] = {
                    'u2': dict(members=[['U2', ['3', '4']]]),
                    'u5': dict(members=[['U5', ['3', '4']]]),
                }
                data['intent_json'] = json.dumps(intent)
            swap(data, 'U2', '3', '4')
            swap(data, 'U5', '3', '4')
            intent = json.loads(data['intent_json'])
            rows = {row['id']: row['status'] for row in intent['annotation_findings']}
            return rows, intent['circuit_devices']['U5']['roles']['scl']

        (loose, scl_loose), (followed, scl_followed) = swapped(False), swapped(True)
        self.assertEqual((loose[pull], loose[scl], scl_loose), ('fail', 'fail', ['4']))  # roles are pad facts
        self.assertEqual((followed[pull], scl_followed), ('pass', ['3']))  # the pad row and the role follow
        self.assertNotEqual(followed[scl], 'fail')  # unverified only: the fixture leaves pad 3's map open

    def test_a_board_without_declarations_compiles_as_before(self):
        bare = json.loads(compiled(declared=False)['intent_json'])  # its parts carry device models all the same
        self.assertEqual(
            [k for k in bare if 'circuit' in k]
            + [
                r['id']
                for r in bare['requirements'] + bare.get('annotation_findings', [])
                if r['id'].startswith('circuit')
            ],
            [],
        )
        self.assertTrue(FIXTURE.build(declared=False).circuit.netlist().devices)
        with_hooks = compiled('intent_fixture')
        with (
            mock.patch.object(circuit, 'findings', return_value=[]),
            mock.patch.object(Spec, 'record', return_value={}),
            mock.patch.object(circuit, 'refresh', return_value=False),
        ):
            without = compiled('intent_fixture')
        self.assertEqual(
            (with_hooks['intent_json'], with_hooks['semantic_hash']), (without['intent_json'], without['semantic_hash'])
        )


class RoutedWiring(unittest.TestCase):
    """A board routed before it declared anything: declarations from the board, wiring from its design."""

    def test_declarations_adopted_later_are_evaluated_on_the_design(self):
        board, data = routed()
        self.assertEqual([k for k in json.loads(data['intent_json']) if 'circuit' in k], [])
        self.assertEqual(circuit.findings(data), [])  # the design alone declares nothing
        source = {row['id']: row['status'] for row in board.circuit_report()}
        found = {row['id']: row for row in circuit.findings(board, design=data)}
        self.assertEqual(
            (source[PAIR], found[PAIR]['status'], found[PAIR]['evidence']['netlist']['stage']),
            ('pass', 'fail', 'swapped'),
        )
        self.assertIn('Q3 source (pad 2) is on VBUS_B, expected the common node CAP_MID', found[PAIR]['reason'])
        self.assertEqual(
            {id: row['status'] for id, row in found.items() if id != PAIR},
            {id: status for id, status in source.items() if id != PAIR},
        )
        self.assertEqual(len(found), 19)  # the overlay's rows; the components declared nothing

    def test_wiring_records_the_design_and_what_differs_from_the_source(self):
        board, data = routed()
        source = board.circuit.netlist(variant='base')
        wired = board.circuit.netlist(variant='base', design=data)
        self.assertEqual(
            wired.wiring,
            dict(semantic_hash=data['semantic_hash'], only_board=[], only_design=[], moved=['Q3.2', 'Q3.3']),
        )
        self.assertEqual(
            (source.wiring, wired.stage, wired.parts['Q3']['pads']),
            (None, 'swapped', {'1': 'CAP_GATE', '2': 'VBUS_B', '3': 'CAP_MID'}),
        )
        self.assertEqual(
            (wired.rails, wired.devices, wired.variants, wired.series),
            (source.rails, source.devices, source.variants, source.series),
        )
        self.assertEqual(
            (wired.rails['GND'], wired.parts['R9']['populated'], wired.parts['Q3']['fitted']),
            ('ground', False, source.parts['Q3']['fitted']),
        )
        self.assertEqual(Netlist.from_design(data).rails, {})  # the design knows none of the rails
        board.part('R99', '1k', 'Interop:Quad', {'1': Pin('1'), '2': Pin('2')}, At(80, 45), 'late').pins(
            **{'1': board.nets['3V3'], '2': board.nets['GND']}
        )
        renamed = copy.deepcopy(data)
        next(c for c in renamed['components'] if c['reference'] == 'J2')['reference'] = 'J7'
        differs = board.circuit.netlist(design=renamed).wiring
        self.assertEqual((differs['only_board'], differs['only_design']), (['J2', 'R99'], ['J7']))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'design.json'
            path.write_text(json.dumps(data))
            for given in (path, tmp):  # the file, or its bundle directory
                wiring = board.circuit.netlist(design=given).wiring
                self.assertEqual(
                    (wiring['path'], len(wiring['sha256']), wiring['semantic_hash']),
                    (str(path), 64, data['semantic_hash']),
                )
        with self.assertRaisesRegex(
            DesignError, 'Wiring of board circuit_switch_fixture asked from a design of intent_fixture'
        ):
            board.circuit.netlist(design=compiled('intent_fixture'))


class Report(unittest.TestCase):
    def test_report_of_the_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = report.write(FIXTURE.build(), tmp, project=PROJECT)
            self.assertEqual(json.loads((Path(tmp) / f'{NAME}-circuit.json').read_text()), json.loads(json.dumps(data)))
            text = (Path(tmp) / f'{NAME}-circuit.md').read_text()
        self.assertEqual(
            (data['schema'], data['name'], sorted(data)),
            (
                'pcbdc-circuit-report/1',
                NAME,
                [
                    'conflicts',
                    'contracts',
                    'coverage',
                    'devices',
                    'gaps',
                    'inputs',
                    'name',
                    'runtime',
                    'schema',
                    'subjects',
                    'summary',
                ],
            ),
        )
        self.assertEqual(data['summary'], dict(**{'pass': 24}, fail=0, unverified=3, blocking=[]))
        self.assertEqual(
            sorted(data['runtime']), ['dirty', 'modified', 'pcbdc_version', 'platform', 'python', 'revision']
        )
        self.assertEqual(
            [
                (b['name'], b['variant'], b['stage'], len(b['netlist_sha256']), 'design' in b)
                for b in data['inputs']['boards']
            ],
            [(NAME, 'base', 'source', 64, False), (NAME, 'service', 'source', 64, False)],
        )
        self.assertEqual(data['inputs']['sources'], PROJECT.sources())
        row = next(row for row in data['contracts'] if row['id'] == 'circuit:pin-on:U5.sdo')
        self.assertEqual(
            {k: row[k] for k in ('subject', 'status', 'cls', 'text')},
            dict(
                subject=NAME,
                status='unverified',
                cls='unknown',
                text='U5.sdo: pin on: pad map of pads 2, 3 is still open for the fitted part',
            ),
        )
        self.assertEqual(
            (row['source'], sorted(row['evidence'])),
            (
                row['evidence']['source'],
                [
                    'board',
                    'checks',
                    'contract',
                    'devices',
                    'expected',
                    'family',
                    'netlist',
                    'source',
                    'unverified',
                    'variant',
                ],
            ),
        )
        self.assertEqual(
            [(g['ref'], g['claim'], g['affects']) for g in data['gaps']],
            [('U5', 'pads', ['circuit:pin-on:U5.sdo']), ('U5', 'pads', ['circuit:part-evidence:U5'])],
        )
        devices = data['devices'][NAME]
        self.assertEqual(
            (
                devices['Q1']['kind'],
                devices['Q1']['roles'],
                devices['Q1']['fitted']['mpn'],
                devices['Q1']['claims']['pads'],
                devices['Q1']['evidence']['mpn'],
            ),
            ('nmos', dict(g=['1'], s=['2'], d=['3']), 'NFET-1', 'verified', 'NFET-1'),
        )
        self.assertEqual(
            (devices['U2'], 'J1' in devices), (dict(kind=None, value='load switch', fitted=None, claims={}), False)
        )  # named by a pull, not modelled
        for line in (
            '# Circuit report: circuit_switch_fixture',
            '**0 fail, 3 unverified, 24 pass.** No hard row blocks.',
            '| circuit_switch_fixture | service | source netlist |',
            '| pass | hard | `circuit:bidirectional-isolation:Q2+Q3` | 11 checks hold |',
            '| **unverified** | unknown | `circuit:pin-on:U5.sdo` | U5 pad 2: pad map open (register drivers; own datasheet not obtained) |',
            '| U5 | pads | U5 pad 2: pad map open (register drivers; own datasheet not obtained) | `circuit:pin-on:U5.sdo` |',
            'None: no row fails.',
            '### `circuit:part-evidence:U5`',
            'Open: pad map of pads 2, 3. Not checked for IMU-V: electrical, mechanical.',
            '- U5 (IMU): fitted IMU-V (C17496470); model ic, evidence IMU-V: register drivers; own datasheet not obtained; pads not verified',
        ):
            self.assertIn(line, text)
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith('## ')],
            ['## Coverage', '## Wiring', '## Contracts', '## Evidence gaps', '## Conflicts', '## Details'],
        )
        self.assertNotIn('### `circuit:open-drain-pulldown:Q1`', text)  # details for what does not pass only

    def test_runtime_says_whether_the_checkout_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(report, 'ENGINE_ROOT', Path(tmp)):
            git = lambda *args: subprocess.run(
                ['git', '-C', tmp, '-c', 'user.name=t', '-c', 'user.email=t@t', *args], capture_output=True, check=True
            )
            git('init', '-q')
            for name in ('a', 'b'):
                Path(tmp, name).write_text(name)
            git('add', 'a', 'b')
            git('commit', '-q', '-m', 'fixture')
            Path(tmp, 'new').write_text('untracked')  # untracked files do not count
            found = [report._runtime()]
            Path(tmp, 'a').write_text('changed')
            Path(tmp, 'b').unlink()
            found.append(report._runtime())
        self.assertEqual(
            [(r['dirty'], r['modified'], len(r['revision'])) for r in found], [(False, 0, 40), (True, 2, 40)]
        )
        self.assertEqual([report._checkout(r) for r in found], [', clean', ', dirty: 2 modified tracked files'])

    def test_report_states_the_wiring_each_board_was_evaluated_on(self):
        board, design = routed()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'design.json'
            path.write_text(json.dumps(design))
            data = report.collect(board, designs={NAME: path}, variant='base')
        (entry,) = data['inputs']['boards']
        self.assertEqual(
            {k: entry[k] for k in ('stage', 'only_board', 'only_design', 'moved')},
            dict(stage='swapped', only_board=[], only_design=[], moved=['Q3.2', 'Q3.3']),
        )
        self.assertEqual(
            (entry['design']['path'], len(entry['design']['sha256']), entry['design']['semantic_hash']),
            (str(path), 64, design['semantic_hash']),
        )
        self.assertEqual(
            (data['summary']['fail'], data['summary']['blocking'], [c['id'] for c in data['conflicts']]),
            (1, [PAIR], [PAIR]),
        )
        text = report.markdown(data)
        for line in (
            f'**1 fail, 3 unverified, 15 pass.** Blocking (hard rows that do not pass): `{PAIR}`.',
            f'| circuit_switch_fixture | base | `{path}`, sha256 {entry["design"]["sha256"][:12]} (swapped; semantic hash {design["semantic_hash"][:12]})',
            '| 2 pads on another net than in the source: Q3.2, Q3.3 |',
            f'### `{PAIR}`',
            'netlist swapped, variant base',
            '- fail: `blocks` VBUS_A VBUS_B: With Q2 off, Q3 off, VBUS_A conducts to VBUS_B besides R9: Q2 body (pad 3 -> 2, CAP_MID), Q3 body (pad 3 -> 2, VBUS_B)',
            '- Q3 (PFET-1): fitted PFET-1 (C1002); model pmos, evidence PFET-1: datasheet: pinning and limits; pads verified',
        ):
            self.assertIn(line, text)

    def test_one_report_covers_boards_and_further_row_sources(self):
        main_board = Netlist('main', dict(R1=part('22R', {1: 'TX', 2: 'J_TX'})), devices=dict(R1=resistor()))
        graph = Graph()
        graph.add(main_board, 'A/main')
        graph.add(Netlist('panel', dict(R9=part('10k', {1: 'RX', 2: '3V3'})), devices=dict(R9=resistor())), 'A/panel')
        link = circuit.row(
            graph, 'system:unit:connects:link', [graph.conducts('A/main/TX', 'A/panel/RX')], expectation='connects'
        )
        self.assertEqual(
            (
                link['status'],
                link['reason'],
                sorted(link['evidence']['instances']),
                link['evidence']['instances']['A/main'],
            ),
            (
                'fail',
                'No path conducts from A/main/TX to A/panel/RX.',
                ['A/main', 'A/panel'],
                dict(board='main', variant=None, netlist=dict(stage='source', sha256=main_board.sha256)),
            ),
        )
        soft = dict(
            circuit.row(graph, 'system:unit:connects:pull', [graph.resistance('A/panel/RX', 'A/panel/3V3')]),
            cls='soft',
            text='RX is pulled up',
        )
        self.assertEqual((soft['status'], list(soft['evidence']['devices'])), ('pass', ['A/panel/R9']))
        data = report.collect([FIXTURE.build(), report.Rows('unit', [link, soft])], name='assembly')
        self.assertEqual(
            (data['name'], data['summary']),
            ('assembly', dict(**{'pass': 25}, fail=1, unverified=3, blocking=['unit/system:unit:connects:link'])),
        )
        self.assertEqual(
            [(row['subject'], row['cls'], row['text']) for row in data['contracts'][-2:]],
            [('unit', 'hard', ''), ('unit', 'soft', 'RX is pulled up')],
        )
        self.assertEqual(
            (data['conflicts'], sorted(data['devices'])),
            (
                [
                    dict(
                        subject='unit',
                        id='system:unit:connects:link',
                        cls='hard',
                        reason='No path conducts from A/main/TX to A/panel/RX.',
                    )
                ],
                [NAME, 'unit'],
            ),
        )
        text = report.markdown(data)
        for line in (
            '| Of | Status | Class | Row | Reason |',
            '| unit | **fail** | hard | `system:unit:connects:link` | No path conducts from A/main/TX to A/panel/RX |',
            '| `unit/system:unit:connects:link` | hard |',
            '### `system:unit:connects:link` (unit)',
            '| circuit_switch_fixture/U5 | pads |',
        ):
            self.assertIn(line, text)
        for wrong in (
            dict(subjects=[report.Rows('unit', []), report.Rows('unit', [])]),
            dict(subjects=report.Rows('unit', []), designs=dict(other='x')),
        ):
            with self.assertRaisesRegex(DesignError, 'different names, a design only for a board among them'):
                report.collect(**wrong)

    def test_selections_decide_the_fitted_parts_of_a_report_run(self):
        selections = dict(
            schema_version=2,
            parts=dict(p1=dict(manufacturer='Other', mpn='BSS138', lcsc='C52895')),
            assignments={NAME: dict(Q1=dict(part='p1', board=NAME))},
        )
        data = report.collect(FIXTURE.build(), selections=selections, variant='base')
        row = next(row for row in data['contracts'] if row['id'] == Q1)
        self.assertEqual(
            (row['status'], row['reason'], len(data['inputs']['selections_sha256'])),
            (
                'unverified',
                'Q1: fitted BSS138 (C52895); evidence is for NFET-1: re-review pads, electrical, mechanical, or claim the model for the fitted '
                'part with evidence.also(...).',
                64,
            ),
        )
        self.assertEqual(
            row['evidence']['devices']['Q1']['fitted'],
            dict(
                manufacturer='Other',
                mpn='BSS138',
                lcsc='C52895',
                origin='selections',
                source=dict(manufacturer='Maker', mpn='NFET-1', lcsc='C1001'),
            ),
        )
        self.assertEqual(data['summary']['blocking'], [Q1, 'circuit:pull:Q1.g'])

    def test_command_reports_and_its_exit_status_follows_hard_rows(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'PCBDC_PROJECT': str(PROJECT.root)}):
            env = dict(os.environ, PYTHONPATH=str(ROOT.parent / 'python'))
            done = subprocess.run(
                [sys.executable, '-m', 'pcbdc.circuit', NAME, '-o', tmp], env=env, capture_output=True, text=True
            )
            self.assertEqual(
                (done.returncode, json.loads(done.stdout), done.stderr),
                (0, dict(**{'pass': 24}, fail=0, unverified=3, blocking=[]), ''),
            )
            self.assertEqual(
                sorted(p.name for p in Path(tmp).iterdir()), [f'{NAME}-circuit.json', f'{NAME}-circuit.md']
            )
            path = Path(tmp) / 'design.json'
            path.write_text(json.dumps(swap(compiled(), 'Q1', '2', '3')))
            with mock.patch('builtins.print') as said:
                self.assertEqual(main([NAME, '--design', str(path), '--variant', 'base', '-o', tmp]), 1)
            self.assertEqual(json.loads(said.call_args.args[0])['blocking'], [Q1])
            written = json.loads((Path(tmp) / f'{NAME}-circuit.json').read_text())
            self.assertEqual(
                (written['inputs']['boards'][0]['design']['path'], written['inputs']['boards'][0]['moved']),
                (str(path), ['Q1.2', 'Q1.3']),
            )
            self.assertEqual(sorted(written['inputs']['sources']), sorted(PROJECT.sources()))

    def test_command_reports_what_a_system_module_gives(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'boards').mkdir()
            (Path(tmp) / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            (Path(tmp) / 'boards/unit.py').write_text(
                'from pcbdc.circuit.report import Rows\n'
                'def system(status="fail"):\n'
                '    return [Rows("unit", [dict(id="system:unit:connects:link", status=status, reason="contact 8 meets contact 3", evidence={})])]\n'
                'def linked():\n    return system("pass")[0]\n'
            )
            with mock.patch.dict(os.environ, {'PCBDC_PROJECT': tmp}), mock.patch('builtins.print'):
                self.assertEqual(main(['--system', 'unit']), 1)
                self.assertFalse((Path(tmp) / 'docs').exists())  # without -o the report is only printed
                self.assertEqual(
                    (
                        main(['--system', 'unit', '-o', 'docs']),
                        main(['--system', 'unit:linked', '-n', 'linked', '-o', 'out']),
                    ),
                    (1, 0),
                )
                with self.assertRaises(SystemExit), mock.patch('sys.stderr'):
                    main(['unit', '--system', 'unit'])
            self.assertEqual(
                json.loads((Path(tmp) / 'docs/unit-circuit.json').read_text())['summary']['blocking'],
                ['system:unit:connects:link'],
            )
            self.assertIn('**0 fail, 0 unverified, 1 pass.**', (Path(tmp) / 'out/linked-circuit.md').read_text())


class PlugIn(unittest.TestCase):
    """What a Stage-2 package does, here in a test: a Spec method, an evaluator and a report section registered
    from outside the package's files."""

    def setUp(self):
        @plugins.extension('probe')
        def probe(spec, pin, net, *, cls='hard'):
            pin, net = spec.pin(pin), spec.net(net)
            return spec.declare('circuit_probes', f'circuit:probe:{pin}', cls, f'{pin} is on {net}', pin=pin, net=net)

        @plugins.evaluator('circuit_probes')
        def probes(graph, items):
            return [
                circuit.row(
                    graph, item['id'], [graph.on_net(*item['pin'].rpartition('.')[::2], item['net'])], probe=item['pin']
                )
                for item in items
            ]

        @plugins.report_section('probes')
        def section(subject, rows):
            return [dict(row=row['id'], status=row['status']) for row in rows if 'probe' in row['evidence']] or None

        for table, name in (
            (plugins.EXTENSIONS, 'probe'),
            (plugins.EVALUATORS, 'circuit_probes'),
            (plugins.REPORT_SECTIONS, 'probes'),
        ):
            self.addCleanup(table.pop, name)

    def board(self, declared=True):
        board = FIXTURE.build(declared=declared)
        self.assertEqual(board.circuit.probe('Q1.d', board.nets['SRC_EN']), 'circuit:probe:Q1.d')
        self.assertEqual(
            board._components()[0].circuit.probe('Q.g', 'GATE', cls='soft'), 'circuit:probe:Q_BAT.g'
        )  # local names in a component
        return board

    def test_method_rows_and_evidence(self):
        board = self.board()
        self.assertEqual(
            board.intent['circuit_probes'],
            [
                dict(id='circuit:probe:Q1.d', pin='Q1.d', net='SRC_EN'),
                dict(id='circuit:probe:Q_BAT.g', pin='Q_BAT.g', net='BAT_GATE'),
            ],
        )
        self.assertEqual(
            [(r['cls'], r['check']) for r in board.intent['requirements'][-2:]],
            [('hard', 'netlist'), ('soft', 'netlist')],
        )
        found = {row['id']: row for row in annotations.findings(board, None)}  # what compilation records
        row = found['circuit:probe:Q1.d']
        self.assertEqual(
            (
                row['status'],
                row['reason'],
                row['evidence']['probe'],
                row['evidence']['netlist']['stage'],
                row['evidence']['devices']['Q1']['fitted']['mpn'],
            ),
            ('pass', 'The check holds', 'Q1.d', 'source', 'NFET-1'),
        )
        self.assertEqual(
            flips(
                self,
                self.board,
                swap_pads('Q1', 2, 3),
                'circuit:probe:Q1.d',
                to='fail',
                says=('Q1 drain (pad 3) is on GND, expected SRC_EN',),
                also=(Q1,),
            ),
            [0],
        )
        self.assertEqual(
            flips(
                self,
                self.board,
                swap_pads('Q_BAT', 1, 2),
                'circuit:probe:Q_BAT.g',
                to='fail',
                also=('circuit:high-side-switch:Q_BAT',),
            ),
            [0],
        )

    def test_declarations_of_a_plug_in_alone_serialise_and_get_the_baseline_row(self):
        board = self.board(declared=False)
        self.assertEqual(
            [r['id'] for r in board.intent['requirements'] if r['id'].startswith('circuit:')],
            [BASELINE, 'circuit:probe:Q1.d', 'circuit:probe:Q_BAT.g'],
        )
        intent = board.to_dict()['design_intent']
        self.assertEqual(
            (sorted(k for k in intent if k.startswith('circuit')), 'Q1' in intent['circuit_devices']),
            (['circuit_devices', 'circuit_netlist', 'circuit_probes'], True),
        )
        self.assertEqual(
            {row['id']: row['status'] for row in board.circuit_report()},
            {'circuit:probe:Q1.d': 'pass', 'circuit:probe:Q_BAT.g': 'pass', BASELINE: 'pass'},
        )

    def test_report_section(self):
        data = report.collect([self.board(), report.Rows('unit', [])])
        self.assertEqual(
            data['probes'],
            {NAME: [dict(row='circuit:probe:Q1.d', status='pass'), dict(row='circuit:probe:Q_BAT.g', status='pass')]},
        )
        text = report.markdown(data)
        self.assertIn(
            '## probes: circuit_switch_fixture\n\n| row | status |\n|---|---|\n| circuit:probe:Q1.d | pass |\n| circuit:probe:Q_BAT.g | pass |\n',
            text,
        )
        self.assertEqual(
            (data['summary']['pass'], [row['cls'] for row in data['contracts'] if 'probe' in row['evidence']]),
            (26, ['hard', 'soft']),
        )


if __name__ == '__main__':
    unittest.main()
