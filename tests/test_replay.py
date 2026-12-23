# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Portable lineage, object integrity and compact native diagnostics contracts."""

import copy
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from pcbdc import replay
from tests.support import requires


class ReplayContracts(unittest.TestCase):
    def spec(self, root):
        source = root / 'original.py'
        source.write_text("""import argparse,json
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--output');p.add_argument('--input');a=p.parse_args()
previous=json.loads((Path(a.input)/'report.json').read_text())['cases'][0]['retained']['physical_digest'] if a.input else 'root'
out=Path(a.output);out.mkdir(parents=True)
(out/'report.json').write_text(json.dumps({'cases':[{'board':'fixture','seed':1,'retained':{'physical_digest':previous+'x','check':{'missing_connection_records':0,'physical_errors':0,'warnings':0},'dangling_copper':0}}]}))
""")
        files = {f'contexts/{c}/project/tools/probe.py': source for c in ('c0', 'c1')}
        expected = lambda physical: [
            dict(
                board='fixture',
                seed=1,
                physical_digest=physical,
                opens=0,
                physical_errors=0,
                warnings=0,
                dangling_copper=0,
            )
        ]
        steps = [
            dict(
                id='s0',
                context='c0',
                target='project-tools/probe.py',
                args=['--output', {'output': 's0'}],
                expected=expected('rootx'),
            ),
            dict(
                id='s1',
                context='c1',
                target='project-tools/probe.py',
                args=['--input', {'step': 's0'}, '--output', {'output': 's1'}],
                expected=expected('rootxx'),
            ),
        ]
        return dict(files=files, contexts={'c0': {}, 'c1': {}}, roots={}, steps=steps)

    def test_relocated_lineage_runs_without_original_files(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-replay-') as tmp:
            root = Path(tmp)
            spec = self.spec(root)
            packed = replay.pack(root / 'first.pcbdcr', **spec)
            self.assertEqual(packed['unique_objects'], 1)
            self.assertEqual(packed['files'], 2)
            (root / 'original.py').unlink()
            shutil.move(root / 'first.pcbdcr', root / 'moved.pcbdcr')
            result = replay.run(root / 'moved.pcbdcr', root / 'replayed')
            self.assertEqual([s['status'] for s in result['steps']], ['reproduced', 'reproduced'])
            self.assertFalse(any(p.is_symlink() for p in (root / 'replayed/inputs').rglob('*')))
            self.assertNotIn(str(root), json.dumps(replay.inspect(root / 'moved.pcbdcr')))

    def test_corruption_paths_and_cyclic_dependencies_are_rejected(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-replay-') as tmp:
            root = Path(tmp)
            spec = self.spec(root)
            replay.pack(root / 'good.pcbdcr', **spec)
            with zipfile.ZipFile(root / 'good.pcbdcr') as source, zipfile.ZipFile(root / 'bad.pcbdcr', 'w') as target:
                for name in source.namelist():
                    target.writestr(name, b'corrupt' if name.startswith('objects/') else source.read(name))
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                replay.unpack(root / 'bad.pcbdcr', root / 'unpacked')
            self.assertFalse((root / 'unpacked').exists())
            bad = copy.deepcopy(spec)
            bad['steps'][0]['args'] = [{'step': 's1'}]
            with self.assertRaisesRegex(ValueError, 'cyclic'):
                replay.pack(root / 'cycle.pcbdcr', **bad)
            bad = copy.deepcopy(spec)
            bad['files']['../escape'] = root / 'original.py'
            with self.assertRaisesRegex(ValueError, 'relative'):
                replay.pack(root / 'escape.pcbdcr', **bad)
            bad = copy.deepcopy(spec)
            bad['steps'][0]['args'] = ['/old/run/input']
            with self.assertRaisesRegex(ValueError, 'absolute'):
                replay.pack(root / 'absolute.pcbdcr', **bad)

    @requires('flatc', 'native', 'kicad')
    def test_native_summary_keeps_selection_and_exact_copper(self):
        from collections import Counter

        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database
        from pcbdc.stages import review_iteration

        project = Path(__file__).resolve().parent / 'project'
        with tempfile.TemporaryDirectory(prefix='pcbdc-access-summary-') as tmp:
            root = Path(tmp)
            write_bundle('access_fixture', root / 'bundle', project=project)
            with Database(root / 'bundle') as db, db.candidate() as initial:
                initial.route(seconds=1, predicates=1)
                baseline = review_iteration(initial, root / 'baseline', 0, 'baseline')
                self.assertTrue(baseline['accepted'], baseline.get('error'))
                initial.protect_checked_connectivity(
                    baseline['check']['connectivity'],
                    physical_digest=baseline['physical_digest'],
                    board_sha256=baseline['check']['board_sha256'],
                )
                options = dict(seconds=10, trial_conflict_nodes=4, plane_taps_first=True)
                with initial.fork() as full, initial.fork() as summary:
                    detailed = full.package_access_realize(**options)
                    compact = summary.package_access_realize(**options, diagnostics='summary')
                    self.assertEqual(full.report()['physical_digest'], summary.report()['physical_digest'])
                    self.assertEqual(
                        [c.dictionary() for c in full.copper()], [c.dictionary() for c in summary.copper()]
                    )
                    self.assertEqual(detailed['state'], compact['state'])
                    self.assertNotIn('"x1":', json.dumps(compact))
                    for a, b in zip(detailed['diagnosis']['terminals'], compact['diagnosis']['terminals'], strict=True):
                        self.assertEqual(a['selected'], b['selected'])
                        self.assertEqual(len(a['alternatives']), b['alternative_count'])
                        self.assertEqual(len(a['failed_alternatives']), b['failed_alternative_count'])
                        self.assertEqual(Counter(f['kind'] for f in a['failed_alternatives']), b['failure_counts'])
                    row = review_iteration(summary, root / 'checked', 1, 'access', previous=baseline)
                    self.assertTrue(row['accepted'], row.get('selection_reasons', row.get('error')))
                    self.assertEqual(row['check']['physical_errors'], 0)


if __name__ == '__main__':
    unittest.main()
