# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`pcbdc export` on a synthetic checked board: the gate, the selection policy, the files and the manifest.

kicad-cli is replaced by a fake that writes what the real one would (Gerber, drill and position files), so the
logic runs without KiCad; the command lines it receives are compared with the intended ones."""

import contextlib
import csv
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from pcbdc import cli, export

CLI = '/opt/kicad/kicad-cli'
RUN = subprocess.run  # the real one, for commands that are neither kicad-cli nor git
BOARD_TEXT = '(kicad_pcb (layers (0 "F.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" signal) (2 "B.Cu" signal)))\n'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def component(ref, value, footprint, procurement=None, **meta):
    metadata = dict(procurement=procurement or {}, population=None, exclude_from_bom=False)
    metadata['exclude_from_position_files'] = False
    metadata.update(meta)
    return dict(reference=ref, value=value, footprint=footprint, metadata_json=json.dumps(metadata, sort_keys=True))


R = 'Resistor_SMD:R_0402_1005Metric'
COMPONENTS = [
    component('R1', '10k', R, dict(kind='component', mpn='RC0402', lcsc='C25744')),
    component('R10', '10k', R, dict(kind='component', mpn='RC0402', lcsc='C25744')),
    component('J1', 'Header', 'Conn:Header', dict(kind='hand_assembly')),
    component('TP1', 'TP', 'Test:Pad', {}, exclude_from_bom=True, exclude_from_position_files=True),
    component('U1', 'MCU', 'Package:QFN-56', dict(kind='component', mpn='MCU-1', note='JLC C2040 checked')),
]
POSES = [
    dict(x=10_000_000, y=20_000_000, angle_udeg=0, bottom=False),
    dict(x=12_000_000, y=20_000_000, angle_udeg=0, bottom=True),
    dict(x=1_000_000, y=1_000_000, angle_udeg=0, bottom=False),
    dict(x=2_000_000, y=2_000_000, angle_udeg=0, bottom=False),
    dict(x=30_000_000, y=15_500_000, angle_udeg=90_000_000, bottom=False),
]
POSITIONS = [  # what kicad-cli pcb export pos writes (y up); TP1 is excluded from position files
    ['R1', '10k', 'R_0402', '10.0000', '-20.0000', '0.0000', 'top'],
    ['R10', '10k', 'R_0402', '12.0000', '-20.0000', '180.0000', 'bottom'],
    ['J1', 'Header', 'Header', '1.0000', '-1.0000', '0.0000', 'top'],
    ['U1', 'MCU', 'QFN-56', '30.0000', '-15.5000', '90.0000', 'top'],
]


def part(footprint, lcsc, selection='source_declared', matching='source_code_unverified', qualification='unqualified'):
    return dict(footprint=footprint, lcsc=lcsc, manufacturer='M', mpn='P-' + lcsc, selection_status=selection,
                jlc_match_status=matching, qualification_status=qualification, selection_note='',
                rotation_offset_deg=None)  # fmt: skip


def assignment(ref, key):
    c = next(c for c in COMPONENTS if c['reference'] == ref)
    procurement = json.loads(c['metadata_json'])['procurement']
    return dict(board='demo', part=key, source_value=c['value'], source_footprint=c['footprint'],
                source_procurement=procurement)  # fmt: skip


def selections():
    parts = dict(
        res=part(R, 'C25744', selection='user_confirmed_jlc_match', matching='catalogue_identity_checked'),
        hdr=part('Conn:Header', '', matching='not_applicable'),
        tp=part('Test:Pad', '', matching='not_applicable'),
        mcu=part('Package:QFN-56', 'C2040', qualification='qualified'),
    )
    refs = dict(R1='res', R10='res', J1='hdr', TP1='tp', U1='mcu')
    rows = {ref: assignment(ref, key) for ref, key in refs.items()}
    return dict(schema_version=2, parts=parts, assignments=dict(demo=rows))


# Decided house orientations of the assembled parts (pcbdc.orient): the resistor and the MCU as KiCad draws them.
ORIENTATIONS = [
    dict(lcsc='C25744', footprint=R, status='solved', rotation_deg=0, offset_mm=[0, 0]),
    dict(lcsc='C2040', footprint='Package:QFN-56', status='solved', rotation_deg=0, offset_mm=[0, 0]),
]


class FakeKicad:
    """Stands for kicad-cli and git: writes the files the real commands write and records every command line."""

    def __init__(self, positions=POSITIONS):
        self.commands, self.positions = [], positions

    def __call__(self, command, **options):
        if command[0] not in ('git', CLI):
            return RUN(command, **options)
        self.commands.append(list(command))
        out = ''
        if command[0] == 'git':
            out = 'abc123\n' if 'rev-parse' in command else ''
        elif command[1:] == ['version']:
            out = '9.0.1\n'
        elif command[3] == 'gerbers':
            folder = Path(command[command.index('--output') + 1])
            for layer in command[command.index('--layers') + 1].split(','):
                (folder / f'demo-{layer.replace(".", "_")}.gbr').write_text('%FSLAX46Y46*%\nG04 x*\nM02*\n')
        elif command[3] == 'drill':
            folder = Path(command[command.index('--output') + 1])
            for name in ('demo-PTH.drl', 'demo-NPTH.drl'):
                (folder / name).write_text('M48\nM30\n')
            Path(command[command.index('--report-path') + 1]).write_text('drill report\n')
        elif command[3] == 'pos':
            with Path(command[command.index('--output') + 1]).open('w', newline='') as stream:
                csv.writer(stream).writerows(
                    [['Ref', 'Val', 'Package', 'PosX', 'PosY', 'Rot', 'Side'], *self.positions]
                )
        return subprocess.CompletedProcess(command, 0, out, '')


class ExportCase(unittest.TestCase):
    """A run directory with one seed: final/ holds the board, its check and request; the bundle beside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()  # on macOS the temporary directory is behind a symlink
        self.addCleanup(__import__('shutil').rmtree, self.tmp)
        bundle = self.tmp / 'bundles/demo'
        bundle.mkdir(parents=True)
        (bundle / 'design.json').write_text(
            json.dumps(dict(name='demo', semantic_hash='d' * 64, components=COMPONENTS))
        )
        self.seed = self.tmp / 'demo/seed-1'
        (self.seed / 'final').mkdir(parents=True)
        self.board = self.seed / 'final/demo-routing-0040-final-kicad.kicad_pcb'
        self.board.write_text(BOARD_TEXT)
        request = dict(bundle=str(bundle), poses=POSES, json_sha256=sha(bundle / 'design.json'))
        self.board.with_suffix('.request.json').write_text(json.dumps(request))
        self.write_check()
        self.selections = self.tmp / 'selections.json'
        self.write_selections(selections())
        self.write_orientations(ORIENTATIONS)
        self.out = self.tmp / 'out'
        self.fake = FakeKicad()
        for target, value in (('subprocess.run', self.fake), ('_kicad_cli', lambda: CLI)):
            patcher = mock.patch.object(export, target, value) if target[0] == '_' else mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_check(self, **changes):
        check = dict(status='checked-routing-complete', board_sha256=sha(self.board), missing_connection_records=0,
                     physical_errors=0, blocking_requirements=[])  # fmt: skip
        check.update(changes)
        self.board.with_suffix('.check.json').write_text(json.dumps(check))

    def write_orientations(self, records):
        data = dict(schema_version=1, house='jlcpcb', records={f'{r["lcsc"]}|{r["footprint"]}': r for r in records})
        (self.tmp / 'orientations.json').write_text(json.dumps(data))

    def write_selections(self, data):
        self.selections.write_text(json.dumps(data, indent=2) + '\n')

    def run_export(self, **options):
        return export.export(self.seed, self.out, selections=self.selections, **options)

    def read_csv(self, name):
        return list(csv.DictReader(io.StringIO((self.out / 'assembly' / name).read_text(), newline='')))


class Gate(ExportCase):
    def test_a_passing_check_gives_a_checked_package(self):
        manifest = self.run_export()
        self.assertEqual((manifest['state'], manifest['reasons']), ('checked', []))
        self.assertFalse(manifest['manufacturing_release'])
        self.assertFalse((self.out / 'QUOTE-ONLY.txt').exists())

    def test_each_failure_refuses_and_quote_only_exports_with_the_reason(self):
        cases = {
            'another file': dict(board_sha256='0' * 64),
            'incomplete': dict(status='checked-incomplete', missing_connection_records=2),
            'blocking requirement: routing-complete (fail)': dict(
                blocking_requirements=[dict(id='routing-complete', status='fail')]
            ),
            'no requirement verdicts': dict(blocking_requirements=None),
        }
        for words, changes in cases.items():
            with self.subTest(words):
                self.write_check(**changes)
                with self.assertRaisesRegex(export.ExportError, 'refused.*' + words.split(':')[0]):
                    self.run_export()
                self.assertFalse(self.out.exists())
                manifest = self.run_export(quote_only=True)
                self.assertEqual(manifest['state'], 'quote-only')
                self.assertTrue(any(words in r for r in manifest['reasons']), manifest['reasons'])
                self.assertIn(words, (self.out / 'QUOTE-ONLY.txt').read_text())
                __import__('shutil').rmtree(self.out)

    def test_quote_only_on_a_passing_board_still_says_quote(self):
        manifest = self.run_export(quote_only=True)
        self.assertEqual((manifest['state'], manifest['reasons']), ('quote-only', ['asked for a quote-only export']))

    def test_a_board_without_its_check_or_design_stops(self):
        self.board.with_suffix('.request.json').write_text(json.dumps(dict(bundle=str(self.tmp), poses=[])))
        with self.assertRaisesRegex(export.ExportError, 'bundle the board was exported from is missing'):
            self.run_export(quote_only=True)
        self.board.with_suffix('.check.json').unlink()
        with self.assertRaisesRegex(export.ExportError, 'No stored check'):
            self.run_export(quote_only=True)


class SelectionPolicy(ExportCase):
    def refused(self, data, pattern, **options):
        self.write_selections(data)
        before = self.selections.read_bytes()
        with self.assertRaisesRegex(export.ExportError, pattern):
            self.run_export(**options)
        self.assertEqual(self.selections.read_bytes(), before)
        self.assertFalse(self.out.exists())

    def test_missing_assignment_names_the_references(self):
        data = selections()
        del data['assignments']['demo']['R10'], data['assignments']['demo']['U1']
        self.refused(data, r'missing assignment.*: R10, U1')

    def test_stale_assignment_and_footprint_mismatch_are_refused(self):
        data = selections()
        data['assignments']['demo']['R1']['source_value'] = '4k7'
        self.refused(data, r'stale assignment.*: R1$')
        data = selections()
        data['parts']['mcu']['footprint'] = 'Package:QFN-48'
        self.refused(data, r'footprint mismatch.*: U1$')

    def test_gate_does_not_bypass_the_selection_policy(self):
        self.write_check(status='checked-incomplete')
        data = selections()
        del data['assignments']['demo']['J1']
        self.refused(data, 'missing assignment.*J1', quote_only=True)

    def test_manual_and_excluded_parts_stay_out_of_bom_and_cpl(self):
        manifest = self.run_export()
        bom, cpl, inventory = (self.read_csv(n) for n in ('bom.csv', 'cpl.csv', 'selected-parts.csv'))
        self.assertEqual([r['Designator'] for r in bom], ['R1,R10', 'U1'])
        self.assertEqual([r['Designator'] for r in cpl], ['R1', 'R10', 'U1'])
        self.assertEqual({r['Designator']: r['Category'] for r in inventory},
                         dict(J1='manual', R1='assembly', R10='assembly', TP1='excluded', U1='assembly'))  # fmt: skip
        self.assertEqual((manifest['assembly']['manual'], manifest['assembly']['excluded']), (['J1'], ['TP1']))

    def test_the_three_classes_are_copied_apart(self):
        manifest = self.run_export()
        rows = {r['Designator']: r for r in self.read_csv('selected-parts.csv')}
        self.assertEqual([rows['R1'][k] for k in ('Selection', 'Matching', 'Qualification')],
                         ['user_confirmed_jlc_match', 'catalogue_identity_checked', 'unqualified'])  # fmt: skip
        self.assertEqual([rows['U1'][k] for k in ('Selection', 'Matching', 'Qualification')],
                         ['source_declared', 'source_code_unverified', 'qualified'])  # fmt: skip
        self.assertEqual(manifest['assembly']['qualification'], dict(unqualified=4, qualified=1))
        self.assertEqual(json.loads(self.selections.read_text()), selections())  # nothing written back

    def test_explicit_import_adds_only_missing_rows_as_source_declared(self):
        data = selections()
        del data['assignments']['demo']['U1'], data['parts']['mcu']
        self.refused(data, 'missing assignment.*U1')
        manifest = self.run_export(add_source_assignments=True)
        saved = json.loads(self.selections.read_text())
        row = saved['assignments']['demo']['U1']
        new = saved['parts'][row['part']]
        self.assertEqual((new['lcsc'], new['selection_status'], new['jlc_match_status'], new['qualification_status']),
                         ('C2040', 'source_declared', 'source_code_unverified', 'unqualified'))  # fmt: skip
        self.assertEqual(saved['parts']['res'], data['parts']['res'])  # earlier choices kept as they were
        self.assertEqual(manifest['assembly']['imported'], ['U1'])
        self.assertEqual(manifest['selections']['sha256_after'], sha(self.selections))
        snapshot = json.loads((self.out / 'assembly/selected-parts.json').read_text())
        self.assertEqual(snapshot['selections_sha256'], sha(self.selections))
        self.assertEqual(snapshot['assignments']['U1'], row)

    def test_import_refuses_an_ambiguous_source(self):
        procurement = dict(kind='component', note='C1111 or C2222')
        self.assertEqual(export.source_codes(procurement), ['C1111', 'C2222'])
        self.assertEqual(export.source_codes(dict(procurement, lcsc='C3')), ['C3'])
        data = dict(schema_version=2, parts={}, assignments={})
        with self.assertRaisesRegex(export.ExportError, 'several LCSC codes'):
            export.import_assignment(data, 'demo', COMPONENTS[4], procurement)
        self.assertEqual(data, dict(schema_version=2, parts={}, assignments={}))

    def test_population_variants_need_a_choice(self):
        variant = component('R2', '1k', R, dict(kind='component'), population='lite')
        records = dict(R2=dict(assignment('R1', 'res'), source_value='1k', source_procurement=dict(kind='component')))
        data = dict(schema_version=2, parts=selections()['parts'], assignments=dict(demo=records))
        design = dict(name='demo', semantic_hash='d', components=[variant])
        with self.assertRaisesRegex(export.ExportError, 'choose one with --assembly: R2'):
            export.assembly_records(design, data, False, None)
        self.assertEqual(
            export.assembly_records(design, data, False, 'full')['records'][0]['category'], 'other-assembly'
        )
        self.assertEqual(export.assembly_records(design, data, False, 'lite')['records'][0]['category'], 'assembly')


class Files(ExportCase):
    def test_kicad_cli_command_lines(self):
        self.run_export()
        kicad = [c for c in self.fake.commands if c[0] == CLI and c[1] == 'pcb']
        layers = 'F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,F.Silkscreen,B.Silkscreen,F.Paste,B.Paste,Edge.Cuts'
        self.assertEqual(kicad[0][:6], [CLI, 'pcb', 'export', 'gerbers', '--layers', layers])
        self.assertEqual(kicad[0][6:8], ['--no-protel-ext', '--subtract-soldermask'])
        self.assertEqual(kicad[1][4:15], ['--format', 'excellon', '--drill-origin', 'absolute', '--excellon-units', 'mm',
                                          '--excellon-zeros-format', 'decimal', '--excellon-oval-format', 'route',
                                          '--excellon-separate-th'])  # fmt: skip
        self.assertEqual(kicad[2][3:11], ['pos', '--format', 'csv', '--units', 'mm', '--side', 'both', '--output'])
        for command in kicad:
            self.assertEqual(command[-1], str(self.board))

    def test_fabrication_and_cpl_content(self):
        self.run_export()
        with zipfile.ZipFile(self.out / 'fabrication/gerbers.zip') as archive:
            names = archive.namelist()
        self.assertEqual(len([n for n in names if n.endswith('.gbr')]), 11)
        self.assertEqual(len([n for n in names if n.endswith('.drl')]), 2)
        self.assertEqual(
            sorted(p.name for p in (self.out / 'fabrication').iterdir()), ['drill-report.txt', 'gerbers.zip']
        )
        cpl = {r['Designator']: r for r in self.read_csv('cpl.csv')}
        self.assertEqual(cpl['R10'], {'Designator': 'R10', 'Mid X': '12.0000', 'Mid Y': '-20.0000',
                                      'Layer': 'Bottom', 'Rotation': '180.0000'})  # fmt: skip
        bom = self.read_csv('bom.csv')
        self.assertEqual(
            list(bom[0]), ['Comment', 'Designator', 'Footprint', 'JLCPCB Part #', 'Quantity', 'Manufacturer', 'MPN']
        )
        self.assertEqual((bom[0]['JLCPCB Part #'], bom[0]['Quantity']), ('C25744', '2'))

    def test_moved_parts_are_refused(self):
        moved = [list(row) for row in POSITIONS]
        moved[3][3] = '31.0000'
        self.fake.positions = moved
        with self.assertRaisesRegex(export.ExportError, 'differ from the exported poses: U1'):
            self.run_export()
        self.assertFalse(self.out.exists())

    def test_manifest(self):
        manifest = self.run_export()
        on_disk = json.loads((self.out / 'manifest.json').read_text())
        self.assertEqual(on_disk, manifest)
        self.assertEqual(manifest['board'], dict(file=self.board.name, sha256=sha(self.board)))
        self.assertEqual(manifest['design'], dict(name='demo', semantic_hash='d' * 64))
        self.assertEqual(manifest['check']['status'], 'checked-routing-complete')
        self.assertEqual(manifest['selections']['sha256'], sha(self.selections))
        self.assertEqual(manifest['runtime']['revision'], 'abc123')
        self.assertEqual(manifest['runtime']['kicad_cli'], '9.0.1')
        files = {
            str(p.relative_to(self.out)): sha(p)
            for p in self.out.rglob('*')
            if p.is_file() and p.name != 'manifest.json'
        }
        self.assertEqual(manifest['files'], files)
        self.assertEqual(manifest['commands'][0][0], 'kicad-cli')
        self.assertIn('OUT/fabrication/drill-report.txt', manifest['commands'][1])
        self.assertNotIn(str(self.tmp), json.dumps({k: v for k, v in manifest.items() if k != 'runtime'}))
        again = export.export(self.seed, self.tmp / 'again', selections=self.selections)
        self.assertEqual(again, manifest)  # the same inputs give the same manifest

    def test_fabrication_only_needs_no_selections(self):
        self.selections.unlink()
        manifest = export.export(self.seed, self.out, fabrication_only=True, selections=self.selections)
        self.assertNotIn('assembly', manifest)
        self.assertFalse((self.out / 'assembly').exists())

    def test_vias_declared_filled_are_ordered_filled(self):
        self.assertNotIn('order_instructions', export.export(self.seed, self.tmp / 'plain', selections=self.selections))
        path = self.tmp / 'bundles/demo/design.json'
        design = json.loads(path.read_text())
        design['intent_json'] = json.dumps(dict(via_treatment={'U1': {'81': 'filled-capped'}}))
        path.write_text(json.dumps(design))
        request = self.board.with_suffix('.request.json')
        request.write_text(json.dumps(dict(json.loads(request.read_text()), json_sha256=sha(path))))
        manifest = self.run_export()
        self.assertIn('U1 pad 81', manifest['order_instructions'][0])
        self.assertIn('filled and capped', (self.out / 'ORDER-INSTRUCTIONS.txt').read_text())
        self.assertIn('ORDER-INSTRUCTIONS.txt', manifest['files'])

    def test_command_line_exit_status(self):
        args = ['export', str(self.seed), '-o', str(self.out), '--selections', str(self.selections)]
        with contextlib.redirect_stdout(io.StringIO()) as text:
            self.assertEqual(cli.main(args), 0)
        self.assertTrue(text.getvalue().startswith('checked: '))
        self.write_check(status='checked-incomplete')
        args[3] = str(self.tmp / 'other')
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(args), 1)
        self.assertIn('refused', error.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([*args, '--quote-only']), 0)


if __name__ == '__main__':
    unittest.main()


class Orientation(ExportCase):
    """The CPL is the house's pose of each part; a part without a decided record stops a full export."""

    def test_a_record_turns_and_moves_the_placement(self):
        mcu = dict(ORIENTATIONS[1], rotation_deg=270, offset_mm=[0.5, -1.0])  # house origin 0.5 right, 1.0 up
        self.write_orientations([ORIENTATIONS[0], mcu])
        self.run_export()
        u1 = {r['Designator']: r for r in self.read_csv('cpl.csv')}['U1']
        # KiCad: (30, -15.5) at 90 degrees. The offset (0.5, +1.0 up) turned by 90 is (-1.0, +0.5).
        self.assertEqual((u1['Mid X'], u1['Mid Y'], u1['Rotation']), ('29.0000', '-15.0000', '0.0000'))

    def test_a_part_without_a_record_refuses_unless_quote_only(self):
        self.write_orientations(ORIENTATIONS[:1])
        with self.assertRaisesRegex(export.ExportError, r'no decided house orientation: U1 \(no record\)'):
            self.run_export()
        manifest = self.run_export(quote_only=True)
        self.assertIn('U1', manifest['reasons'][-1])
        self.assertEqual(manifest['assembly']['orientations']['unverified'], ['U1'])

    def test_unresolved_records_do_not_pass(self):
        self.write_orientations([ORIENTATIONS[0], dict(ORIENTATIONS[1], status='unresolved', reason='tie')])
        with self.assertRaisesRegex(export.ExportError, r'U1 \(tie\)'):
            self.run_export()

    def test_bottom_side_takes_only_records_that_look_the_same_from_below(self):
        self.write_orientations([dict(ORIENTATIONS[0], rotation_deg=90), ORIENTATIONS[1]])
        with self.assertRaisesRegex(export.ExportError, r'R10 \(bottom side\)'):
            self.run_export()

    def test_a_saved_rotation_offset_replaces_the_record(self):
        data = selections()
        data['parts']['mcu']['rotation_offset_deg'] = 180
        self.write_selections(data)
        self.write_orientations(ORIENTATIONS[:1])
        self.run_export()
        self.assertEqual({r['Designator']: r for r in self.read_csv('cpl.csv')}['U1']['Rotation'], '270.0000')
