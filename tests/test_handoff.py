# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.handoff: the review pack of a saved board and its completeness, on a synthetic saved board, a small project
with part cards, and a stand-in for kicad-cli that writes each file it is asked for; and what verify() says of a
directory as the next person finds it."""

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from pcbdc import handoff, specs
from pcbdc.export import ExportError
from pcbdc.project import file_digest
from tests.test_part_specs import board, index

ROOT = Path(__file__).resolve().parents[1]
BOARD_TEXT = """(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
 (footprint "a" (model "${KIPRJMOD}/libraries/Models3d/abc.step"))
 (footprint "b" (model "${KICAD10_3DMODEL_DIR}/Connector_USB.3dshapes/x.step")))
"""
SW = dict(id='net-class:SW', cls='hard', status='fail', scope='length 9.37 mm > 6 mm',
          evidence=dict(net='SW', kind='switch_node', length_nm=9_370_000, area_mm2=5.6, vias=0,
                        used_layers=['F.Cu']))  # fmt: skip
FAKE_CLI = """#!{python}
import sys
from pathlib import Path
args = sys.argv[1:]
if args == ['version']:
    print('10.0.0-fake')
elif 'drc' in args:
    import json, os
    assert '--save-board' not in args
    board = Path(args[-1])
    assert 'pcbdc-verify-' in str(board)  # never the package itself
    opens = json.loads(os.environ.get('FAKE_OPENS', '[]'))
    errors = [dict(severity='warning')] + [dict(severity='error')] * int(os.environ.get('FAKE_ERRORS', 0))
    Path(args[args.index('-o') + 1]).write_text(json.dumps(dict(violations=errors, unconnected_items=opens)))
elif '-o' in args:
    Path(args[args.index('-o') + 1]).write_text('render')
"""


def saved(root, *, project_file=True, matching=True, intent=None, rows=()):
    """A seed directory as a run leaves it: final/cards.kicad_pcb with its project, request, bundle and check."""
    final = root / 'run' / 'seed-1' / 'final'
    bundle = root / 'run' / 'bundle'
    final.mkdir(parents=True)
    bundle.mkdir()
    (bundle / 'design.json').write_text(json.dumps(dict(name='cards', intent_json=json.dumps(intent or {}))))
    path = final / 'cards.kicad_pcb'
    path.write_text(BOARD_TEXT)
    (final / 'libraries' / 'Models3d').mkdir(parents=True)
    (root / 'store.step').write_text('solid')
    (final / 'libraries' / 'Models3d' / 'abc.step').symlink_to(root / 'store.step')  # as a shared asset store may
    if project_file:
        (final / 'cards.kicad_pro').write_text('{}\n')
    (final / 'cards.request.json').write_text(
        json.dumps(dict(bundle=str(bundle), json_sha256=file_digest(bundle / 'design.json')))
    )
    rows = [dict(id='decouple:U1', cls='hard', status='pass', text='C1 at U1'), SW, *rows]
    check = dict(board_sha256=file_digest(path) if matching else '0' * 64, status='checked-routing-complete',
                 requirements=rows, blocking_requirements=[] if matching else [SW])  # fmt: skip
    (final / 'cards.check.json').write_text(json.dumps(check))
    return root / 'run' / 'seed-1'


def project(root):
    (root / 'boards').mkdir(parents=True)
    (root / 'pcbdc.toml').write_text('[project]\nname = "cards"\nboards = "boards"\n')
    (root / 'boards' / 'cards.py').write_text(
        f'import sys\nsys.path.insert(0, {str(ROOT)!r})\nfrom tests.test_part_specs import board\n\n\n'
        'def build():\n    return board()\n'
    )
    path = specs.receipt_path(root, 'cards')
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(specs.verify(board(), 'cards', None, index(root))))
    return root


class Pack(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.saved_env = dict(os.environ)
        cli = self.root / 'kicad-cli'
        cli.write_text(FAKE_CLI.format(python=sys.executable))
        cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
        os.environ['PCBDC_KICAD_CLI'] = str(cli)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)

    def items(self, manifest):
        return {i['item']: i for i in manifest['items']}

    def test_a_complete_pack(self):
        source, root = saved(self.root), project(self.root / 'project')
        out = self.root / 'pack'
        manifest = handoff.pack(source, out, project=root)
        self.assertEqual(manifest['status'], 'complete', manifest['items'])
        self.assertEqual(manifest['runtime']['kicad'], '10.0.0-fake')
        for name in ('board/cards.kicad_pcb', 'board/cards.kicad_pro', 'board/cards.check.json',
                     'renders/F-Cu.svg', 'renders/B-Silkscreen.svg', 'renders/3d-angle.png',
                     'parts/cards.part-specs.json', 'requirements.md', 'critical-nets.md'):  # fmt: skip
            self.assertIn(name, manifest['files'])
            self.assertTrue((out / name).is_file(), name)
        self.assertEqual(manifest['files']['board/cards.kicad_pcb'], file_digest(source / 'final' / 'cards.kicad_pcb'))
        requirements = (out / 'requirements.md').read_text()
        self.assertLess(requirements.index('net-class:SW'), requirements.index('decouple:U1'))  # worst first
        self.assertIn('| SW | switch_node | 9.37 | 5.60 | 0 | F.Cu | fail | length 9.37 mm > 6 mm |',
                      (out / 'critical-nets.md').read_text())  # fmt: skip
        notes = self.items(manifest)
        self.assertEqual((notes['critical nets']['ok'], notes['critical nets']['blocks']), (False, False))
        self.assertTrue(notes['part cards']['ok'])
        self.assertTrue(notes['clean copy']['ok'], notes['clean copy'])
        self.assertEqual({p.name for p in (out / 'board').iterdir()},
                         {'cards.kicad_pcb', 'cards.kicad_pro', 'cards.check.json'})  # fmt: skip
        self.assertNotIn('pin map', notes)  # the board assigns no processor pins
        self.assertIn('**Complete**', (out / 'README.md').read_text())
        self.assertIn('not a manufacturing release', (out / 'README.md').read_text())

    def test_what_is_missing_is_said_and_blocks(self):
        source = saved(self.root, project_file=False, matching=False)
        manifest = handoff.pack(source, self.root / 'pack', renders=False, project=self.root / 'none')
        self.assertEqual(manifest['status'], 'incomplete')
        items = self.items(manifest)
        self.assertEqual(
            {k for k, i in items.items() if i['blocks']}, {'board', 'check', 'part cards', 'renders', 'clean copy'}
        )
        self.assertIn('no .kicad_pro', items['board']['said'])
        self.assertIn('the stored check is of another file', items['check']['said'])
        self.assertIn('not made (--no-renders)', items['renders']['said'])
        readme = (self.root / 'pack' / 'README.md').read_text()
        self.assertIn('**Incomplete**', readme)
        self.assertIn('| renders | blocks |', readme)

    def test_a_stale_receipt_blocks(self):
        source, root = saved(self.root), project(self.root / 'project')
        receipt = specs.receipt_path(root, 'cards')
        receipt.write_text(json.dumps(dict(json.loads(receipt.read_text()), key='old')))
        manifest = handoff.pack(source, self.root / 'pack', project=root)
        self.assertEqual(self.items(manifest)['part cards']['said'], 'receipt stale: run pcbdc parts verify')
        self.assertEqual(manifest['status'], 'incomplete')

    def test_the_pin_map_goes_with_a_board_that_assigns_pins(self):
        intent = dict(placement_guidance=dict(mcu_pin_functions={'U1': {}}))
        source = saved(self.root, intent=intent)
        items = self.items(handoff.pack(source, self.root / 'pack', renders=False))
        self.assertTrue(items['pin map']['blocks'])
        (self.root / 'run' / 'bundle' / 'pin-map.csv').write_text('signal,pad\n')
        manifest = handoff.pack(source, self.root / 'pack2', renders=False)
        self.assertTrue(self.items(manifest)['pin map']['ok'])
        self.assertIn('firmware/pin-map.csv', manifest['files'])

    def test_known_faults_are_listed_and_open_ones_block(self):
        def fault(status, severity, who=None):
            return dict(id='power:backfeed', cls='hard', status=status, text='t', check='netlist',
                        evidence=dict(severity=severity, accepted_by=who))  # fmt: skip

        for rows, blocks, said in (
            ([fault('fail', 'major')], True, 'open: power:backfeed (major)'),
            ([fault('unverified', 'major', 'Lena')], False, 'recorded: power:backfeed (major, accepted by Lena)'),
        ):
            with self.subTest(said), tempfile.TemporaryDirectory() as folder:
                source = saved(Path(folder), rows=rows)
                found = self.items(handoff.pack(source, Path(folder) / 'pack', renders=False))['known faults']
                self.assertEqual((found['blocks'], found['said']), (blocks, said))

    def package(self):
        """A complete pack, away from the run that made it."""
        source, root = saved(self.root), project(self.root / 'project')
        handoff.pack(source, self.root / 'pack', project=root)
        return self.root / 'pack'

    def judged(self, folder):
        report = handoff.verify(folder)
        return report['status'], {i['item']: i['said'] for i in report['items'] if i['blocks']}

    def test_verify_finds_what_went_missing(self):
        pack = self.package()
        before = {p: file_digest(p) for p in pack.rglob('*') if p.is_file()}
        self.assertEqual(self.judged(pack), ('complete', {}))
        said = {i['item']: i['said'] for i in handoff.verify(pack)['items']}
        self.assertIn('1 of 1 project models left out', said['3D models'])
        self.assertEqual({p: file_digest(p) for p in pack.rglob('*') if p.is_file()}, before)  # nothing written
        (pack / 'board/cards.kicad_pro').unlink()
        (pack / 'requirements.md').write_text('edited')
        status, blocks = self.judged(pack)
        self.assertEqual((status, set(blocks)), ('incomplete', {'manifest', 'project file'}))
        self.assertIn('requirements.md', blocks['manifest'])

    def test_verify_runs_kicad_again(self):
        pack = self.package()
        os.environ['FAKE_ERRORS'] = '2'
        self.assertEqual(self.judged(pack)[1], {'DRC again': '2 errors, 0 opens, 1 warnings'})
        os.environ.update(FAKE_ERRORS='0', FAKE_OPENS='[{}]')
        self.assertEqual(self.judged(pack)[1], {'DRC again': '0 errors, 1 opens, 1 warnings'})
        os.environ['PCBDC_KICAD_CLI'] = str(self.root / 'nowhere')
        self.assertIn('DRC again', self.judged(pack)[1])  # no verdict is no pass

    def test_verify_judges_a_directory_put_together_by_hand(self):
        folder = self.root / 'example'
        (folder / 'boards').mkdir(parents=True)
        (folder / 'main.kicad_pcb').write_text('(kicad_pcb (footprint "a" (model "/Users/x/m.step")))')
        (folder / 'README.md').write_text('![board](board.png) [web](https://x.y) [top](#top) [src](boards/)')
        (folder / 'boards' / 'main.py').write_text('# firmware reads pin-map.csv')
        (folder / 'data').symlink_to(self.root)
        status, blocks = self.judged(folder)
        self.assertEqual(set(blocks), {'links', 'project file', 'page links', 'pin map'})
        self.assertEqual(blocks['page links'], 'files that are not there: README.md -> board.png')
        notes = {i['item']: i['said'] for i in handoff.verify(folder)['items'] if not i['ok'] and not i['blocks']}
        self.assertEqual(notes['3D models'], 'paths of one machine: /Users/x/m.step')
        (self.root / 'empty').mkdir()
        self.assertEqual(set(self.judged(self.root / 'empty')[1]), {'board'})
        with self.assertRaises(ExportError):
            handoff.verify(self.root / 'nothing')

    def test_refuses_a_directory_in_use(self):
        source = saved(self.root)
        (self.root / 'pack').mkdir()
        (self.root / 'pack' / 'x').write_text('x')
        with self.assertRaises(ExportError):
            handoff.pack(source, self.root / 'pack', renders=False)


if __name__ == '__main__':
    unittest.main()
