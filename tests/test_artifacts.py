# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Run-output artifact levels: level resolution, compact checks, de-duplication, seed pruning."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import artifacts


def connectivity():
    return dict(
        groups=[dict(net=0, pads=[0, 1]), dict(net=1, pads=[2]), dict(net=1, pads=[3])],
        planes=[],
        diff_pairs=[dict(a='D+', b='D-', status='pass')],
        reference_continuity=[{'status': 'pass'}],
        copper=[dict(x1=0, y1=0, x2=1, y2=1, net=0)] * 50,
        scope='KiCad inspection',
        board_sha256='b',
        power=dict(
            status='checked',
            requirements=[dict(id='ampacity', status='pass', reason='ok', samples=[1] * 20)],
            cases=[dict(tree='5V', targets=[])] * 10,
            frozen_input_sha256='f',
        ),
    )


def write_check(directory, stem='b-routing-0044-final-kicad'):
    conn = connectivity()
    (directory / f'{stem}.connectivity.json').write_text(json.dumps(conn))
    (directory / f'{stem}.drc.json').write_text('{}')
    return dict(
        board_sha256='b',
        raw_report=str(directory / f'{stem}.drc.json'),
        missing_connection_records=1,
        physical_errors=0,
        warnings=2,
        requirements=[dict(id='routing-complete', status='fail')],
        connectivity=conn,
    )


class LevelTests(unittest.TestCase):
    def test_resolution_and_aliases(self):
        self.assertEqual(artifacts.resolve_level(), 'lean')
        self.assertEqual(artifacts.resolve_level('stages'), 'stages')
        self.assertEqual(artifacts.resolve_level(all_artifacts=True), 'all')
        self.assertEqual(artifacts.resolve_level(planner_artifacts='all'), 'planner')
        self.assertEqual(artifacts.resolve_level('all', planner_artifacts='all'), 'all')
        self.assertEqual(artifacts.resolve_level('lean', planner_artifacts='final'), 'lean')
        with self.assertRaises(ValueError):
            artifacts.resolve_level('everything')

    def test_library_default_keeps_earlier_output(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(artifacts.ENV, None)
            self.assertEqual(artifacts.level(), 'stages')
            row = dict(check=dict(board_sha256='b', raw_report='/x.drc.json', connectivity=connectivity()))
            self.assertIs(artifacts.persisted(row), row)

    def test_should_prune_only_clean_complete_lean_seeds(self):
        case = dict(status='checked-complete', retained=dict(checkpoint='x.pcst'))
        self.assertTrue(artifacts.should_prune(case, 'lean'))
        self.assertFalse(artifacts.should_prune(case, 'stages'))
        self.assertFalse(artifacts.should_prune(dict(case, status='checked-partial'), 'lean'))
        self.assertFalse(artifacts.should_prune(dict(case, stage_failures=[{}]), 'lean'))
        self.assertFalse(artifacts.should_prune(dict(case, status='operation-failed', error={}), 'lean'))


class CompactCheckTests(unittest.TestCase):
    def test_compact_keeps_consumer_fields_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            check = write_check(tmp)
            row = dict(stage='final-kicad', check=check, native=dict(connectivity=dict(groups=[], copper=[])))
            compact = artifacts.compact_rows(row)
            self.assertIn('copper', row['check']['connectivity'])  # no mutation
            conn = compact['check']['connectivity']
            self.assertEqual(conn['detail'], 'summary')
            self.assertNotIn('copper', conn)
            self.assertEqual(
                conn['groups'], check['connectivity']['groups']
            )  # replay roots, preservation, checked links
            self.assertEqual(conn['diff_pairs'], check['connectivity']['diff_pairs'])  # critical_report
            self.assertEqual(
                (conn['group_count'], conn['split_nets'], conn['extra_partitions'], conn['copper_items']), (3, 1, 1, 50)
            )
            self.assertEqual(conn['power']['requirements'], [dict(id='ampacity', status='pass', reason='ok')])
            self.assertEqual(conn['power']['case_count'], 10)
            self.assertEqual(conn['file'], 'b-routing-0044-final-kicad.connectivity.json')
            self.assertEqual(compact['native'], row['native'])  # native rows are not KiCad checks
            for key in ('missing_connection_records', 'physical_errors', 'warnings', 'requirements', 'board_sha256'):
                self.assertEqual(compact['check'][key], check[key])
            self.assertEqual(artifacts.full_connectivity(compact['check']), check['connectivity'])
            self.assertEqual(artifacts.compact_rows(compact), compact)  # idempotent
            path = tmp / 'b-routing-0044-final-kicad.check.json'
            path.write_text(json.dumps(compact['check']))
            self.assertEqual(artifacts.load_check(path), check)
            self.assertLess(len(json.dumps(compact)), len(json.dumps(row)) / 2)
            (tmp / 'b-routing-0044-final-kicad.connectivity.json').write_text('{}')
            with self.assertRaises(ValueError):
                artifacts.load_check(path)

    def test_native_proposal_geometry_becomes_a_count(self):
        row = dict(
            checkpoint='x.pcst',
            native=dict(
                detailed=dict(access_proposals=[{'pad': 1}] * 3, failures=[{'pad': 2}]), connectivity=dict(groups=[])
            ),
        )
        compact = artifacts.compact_rows(dict(iterations=[row], retained=row))
        detailed = compact['retained']['native']['detailed']
        self.assertEqual((detailed['access_proposal_count'], detailed['failures']), (3, [{'pad': 2}]))
        self.assertNotIn('access_proposals', detailed)
        self.assertEqual(len(row['native']['detailed']['access_proposals']), 3)

    def test_dumps_only_changes_lean(self):
        with tempfile.TemporaryDirectory() as tmp:
            check = write_check(Path(tmp))
            with mock.patch.dict(os.environ, {artifacts.ENV: 'all'}):
                self.assertEqual(artifacts.dumps(dict(check=check)), json.dumps(dict(check=check), indent=2) + '\n')
            with mock.patch.dict(os.environ, {artifacts.ENV: 'lean'}):
                text = artifacts.dumps(dict(check=check))
                self.assertGreater(text.count('\n'), 1)  # small files stay indented
                self.assertEqual(json.loads(text)['check']['connectivity']['detail'], 'summary')
                big = artifacts.dumps(dict(rows=[check] * 400))
                self.assertEqual(big.count('\n'), 1)

    def test_lean_save_writes_compact(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {artifacts.ENV: 'lean'}):
            tmp = Path(tmp)
            check = write_check(tmp)
            self.assertEqual(artifacts.persisted(dict(check=check))['check']['connectivity']['detail'], 'summary')


class DuplicateTests(unittest.TestCase):
    def test_dedupe_bundles_links_only_identical_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, design in (('core', 'A'), ('core-swaps-s1', 'B'), ('core-copy', 'A')):
                (root / name).mkdir()
                (root / name / 'design.json').write_text(design * 1000)
                (root / name / 'bundle.json').write_text('{}')
            report = artifacts.dedupe_bundles(root)
            self.assertTrue(os.path.samefile(root / 'core/design.json', root / 'core-copy/design.json'))
            self.assertFalse(os.path.samefile(root / 'core/design.json', root / 'core-swaps-s1/design.json'))
            self.assertEqual((root / 'core-copy/design.json').read_text(), 'A' * 1000)
            self.assertEqual(report['saved_bytes'], 1000 + 2 * 2)
            self.assertEqual(artifacts.dedupe_bundles(root)['saved_bytes'], 0)


class PruneTests(unittest.TestCase):
    def seed(self, root):
        name = 'b-routing'
        files = {
            'placement/b-routing-0000-fresh-source-placement.pcst': 'p',
            'placement/b-routing-0000-fresh-source-placement.iteration.json': '{}',
            'placement/b-routing-F.Cu-0000-fresh-source-placement-accepted.png': 'png',
            'placement/b-routing-F.Cu-0000-fresh-source-placement-accepted.scene.json': '{}',
            'png/b-routing-F.Cu-0000-fresh-source-placement-accepted.png': 'png',
            'finish/b-routing-0004-fresh-source-finish.pcst': 'f',
            'finish/planned-seed.pcst': 's',
            'fanout-trial/base/ab12.pcgr': 'grid',
            'finish/plan-summary.json': '{}',
            'final/b-routing-0044-final-kicad.pcst': 'final',
            'final/b-routing-0044-final-kicad.kicad_pcb': 'pcb',
            'final/b-routing-0044-final-kicad.kicad_pro': '{}',
            'final/b-routing-0044-final-kicad.check.json': '{}',
            'final/b-routing-0044-final-kicad.request.json': '{}',
            'final/b-routing-0044-final-kicad.inspect.request.json': '{}',
            'final/b-routing-0044-final-kicad.rules.json': '{}',
            'final/b-routing-0044-final-kicad.iteration.json': '{}',
            'final/b-routing-0044-final-kicad.review-evidence.json': '{}',
            'final/b-routing-F.Cu-0044-final-kicad-accepted.png': 'png',
            'final/b-routing-F.Cu-0044-final-kicad-accepted.scene.json': '{}',
            'final/fp-lib-table': '()',
            'final/assets/footprints/x.kicad_mod': 'fp',
            'round-1/final/b-routing-0044-final-kicad.pcst': 'other round',
        }
        for relative, text in files.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(text)
        write_check(root / 'final', 'b-routing-0044-final-kicad')
        (root / 'final/b-routing-0044-final-kicad.export.json').write_text(
            json.dumps(dict(pad_positions={'U1': []}, native_coordinate_errors=[], connectivity=connectivity()))
        )
        placement = dict(
            stage='fresh-source-placement',
            checkpoint=str(root / 'placement/b-routing-0000-fresh-source-placement.pcst'),
            render=dict(pngs=[str(root / 'placement/b-routing-F.Cu-0000-fresh-source-placement-accepted.png')]),
            published_pngs=[
                dict(png=str(root / 'png/b-routing-F.Cu-0000-fresh-source-placement-accepted.png'), sha256='x')
            ],
        )
        finish = dict(
            stage='fresh-source-finish', checkpoint=str(root / 'finish/b-routing-0004-fresh-source-finish.pcst')
        )
        final = dict(
            stage='final-kicad',
            checkpoint=str(root / 'final/b-routing-0044-final-kicad.pcst'),
            render=dict(pngs=[str(root / 'final/b-routing-F.Cu-0044-final-kicad-accepted.png')]),
        )
        return dict(status='checked-complete', iterations=[placement, finish, final], retained=final)

    def test_sources_are_copied_only_where_something_needs_them(self):
        self.assertFalse(artifacts.keeps_sources('lean', False))
        self.assertTrue(artifacts.keeps_sources('lean', True))
        self.assertTrue(artifacts.keeps_sources('stages', False))

    def test_prune_keeps_result_and_updates_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = self.seed(root)
            report = artifacts.prune_seed(root, case)
            left = sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file())
            self.assertEqual(
                left,
                sorted(
                    [
                        'final/assets/footprints/x.kicad_mod',
                        'final/fp-lib-table',
                        'final/b-routing-0044-final-kicad.check.json',
                        'final/b-routing-0044-final-kicad.connectivity.json',
                        'final/b-routing-0044-final-kicad.drc.json',
                        'final/b-routing-0044-final-kicad.pcst',
                        'final/b-routing-0044-final-kicad.export.json',
                        'final/b-routing-0044-final-kicad.iteration.json',
                        'final/b-routing-0044-final-kicad.kicad_pcb',
                        'final/b-routing-0044-final-kicad.kicad_pro',
                        'final/b-routing-0044-final-kicad.request.json',
                        'final/b-routing-0044-final-kicad.review-evidence.json',
                        'final/b-routing-0044-final-kicad.rules.json',
                        'final/b-routing-F.Cu-0044-final-kicad-accepted.png',
                        'finish/plan-summary.json',
                        'placement/b-routing-0000-fresh-source-placement.pcst',
                        'round-1/final/b-routing-0044-final-kicad.pcst',
                    ]
                ),
            )
            exported = json.loads((root / 'final/b-routing-0044-final-kicad.export.json').read_text())
            self.assertEqual(exported['pad_positions'], {'U1': []})
            self.assertNotIn('copper', exported['connectivity'])
            self.assertFalse((root / 'png').exists())
            placement, finish, final = case['iterations']
            self.assertEqual((placement['render']['pngs'], placement['render']['pruned_pngs']), ([], 1))
            self.assertEqual((placement['published_pngs'], placement['published_pngs_pruned']), ([], 1))
            self.assertNotIn('checkpoint_pruned', placement)
            self.assertTrue(finish['checkpoint_pruned'])
            self.assertEqual(len(final['render']['pngs']), 1)
            self.assertIn('finish/planned-seed.pcst', report['removed'])
            self.assertFalse((root / 'fanout-trial').exists())
            for relative in report['removed']:
                self.assertFalse((root / relative.rstrip('/')).exists())


if __name__ == '__main__':
    unittest.main()
