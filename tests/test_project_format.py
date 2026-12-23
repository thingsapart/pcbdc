# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Floating shared-asset projects, single-file revisions and purchasing isolation."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pcbdc
from pcbdc.compiler import compile_design, write_bundle
from pcbdc.project import Project, assignment, clone_board, upgrade
from tests.support import requires_flatc

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 board=Board('unit',outline=Outline(((0,0),(20,0),(20,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 board.footprints_from('footprints')
 net=board.net('N')
 board.part('J1','terminal','Interop:Pad',{'1':Pin('1')},At(10,10),'test').pins(**{'1':net})
 return board
"""


class ProjectFormatContracts(unittest.TestCase):
    @requires_flatc
    def test_single_file_revisions_global_fallback_and_project_precedence(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-project-format-') as tmp:
            root = Path(tmp)
            project = root / 'project'
            (project / 'boards').mkdir(parents=True)
            global_assets = root / 'library'
            target = global_assets / 'footprints/Interop/Pad.kicad_mod'
            target.parent.mkdir(parents=True)
            shutil.copy2(ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod', target)
            (project / 'pcbdc.toml').write_text(
                '[project]\nboards="boards"\nassets="assets"\nselections="selections.json"\n[assets]\nglobal='
                + json.dumps([str(global_assets)])
                + '\n'
            )
            (project / 'boards/unit.py').write_text(SOURCE)
            # Deliberately irrelevant: no installed-version pin is required or read.
            (project / 'pcbdc-lock.json').write_text('not a required build input')
            with patch.dict(os.environ, {'PCBDC_ASSET_PATH': ''}):
                first, _ = compile_design('unit', project=project)
                self.assertEqual(first['assets'][0]['text'], target.read_text())
                target.write_text(target.read_text() + '\n')
                second, _ = compile_design('unit', project=project)
                self.assertNotEqual(first['assets'][0]['sha256'], second['assets'][0]['sha256'])
                local = project / 'assets/footprints/Interop/Pad.kicad_mod'
                local.parent.mkdir(parents=True)
                local.write_text(target.read_text() + '\n')
                chosen, _ = compile_design('unit', project=project)
                self.assertEqual(chosen['assets'][0]['text'], local.read_text())
                pretty = project / 'assets/footprints/Interop.pretty/Pad.kicad_mod'
                pretty.parent.mkdir(parents=True)
                pretty.write_text(local.read_text())
                pretty_source = SOURCE.replace("Board('unit'", "Board('pretty_unit'").replace(
                    "footprints_from('footprints')", "footprints_from('footprints/Interop.pretty')"
                )
                (project / 'boards/pretty_unit.py').write_text(pretty_source)
                pretty_ir, _ = compile_design('pretty_unit', project=project)
                self.assertEqual(pretty_ir['assets'][0]['identity'], 'Interop:Pad')
                self.assertEqual(pretty_ir['assets'][0]['text'], local.read_text())

                (project / 'boards/unit_r2.py').write_text(SOURCE.replace("Board('unit'", "Board('unit_r2'"))
                copied, _ = compile_design('boards/unit_r2.py', project=project)
                self.assertEqual(copied['name'], 'unit_r2')
                self.assertEqual(chosen['pads'], copied['pads'])
                self.assertEqual(Project.open(project).selections, project.resolve() / 'selections.json')
                bundle = root / 'bundle'
                report = write_bundle('unit_r2', bundle, project=project, shared_assets=False)
                self.assertEqual(report['toolchain']['policy'], 'the installed pcbdc, not pinned')
                self.assertEqual(report['toolchain']['version'], pcbdc.__version__)
                self.assertFalse(any(p.is_symlink() for p in bundle.rglob('*')))
                shutil.rmtree(global_assets)
                shutil.rmtree(project)
                for asset in json.loads((bundle / 'bundle.json').read_text())['assets']:
                    self.assertTrue((bundle / asset['path']).is_file())

    def test_selection_migration_preserves_parts_and_isolates_revision_assignments(self):
        data = dict(
            schema_version=1,
            parts={'part': dict(footprint='Lib:Part', qualification_status='unqualified')},
            assignments={'R1': dict(board='first', part='part', source_value='10k', source_footprint='Lib:Part')},
        )
        migrated = upgrade(data)
        copied = clone_board(migrated, 'first', 'second')
        self.assertEqual(copied['parts'], data['parts'])
        assignment(copied, 'second', 'R1')['source_value'] = '22k'
        self.assertEqual(assignment(copied, 'first', 'R1')['source_value'], '10k')
        self.assertEqual(assignment(data, 'first', 'R1')['source_value'], '10k')
        with self.assertRaises(ValueError):
            clone_board(copied, 'first', 'second')


if __name__ == '__main__':
    unittest.main()
