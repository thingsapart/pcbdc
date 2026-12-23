# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.clean on a small project: what is kept and why, and that a deletion touches nothing else."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from pcbdc import clean
from pcbdc.project import Project

OLD = time.time() - 10 * 86400


class Clean(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.top = Path(temporary.name).resolve()
        self.root = self.top / 'project'
        for d in ('boards', 'panels', 'assets', 'runs'):
            (self.root / d).mkdir(parents=True)
        (self.top / 'output').mkdir()
        self.config('roots = ["runs", "../output"]\ncurrent = "panels"')

    def config(self, clean_table):
        (self.root / 'pcbdc.toml').write_text(f'[project]\n[clean]\n{clean_table}\n')

    def make(self, where, name, record, days=0):
        d = self.root / where / name
        d.mkdir(parents=True)
        for file, data in record.items():
            (d / file).write_text(data if isinstance(data, str) else json.dumps(data))
        for p in (*d.iterdir(), d):
            os.utime(p, (OLD + days * 86400,) * 2)
        return d

    def run_dir(self, name, board='main', opens=(0,), days=0):
        cases = [dict(board=board, seed=i + 1, opens=n) for i, n in enumerate(opens)]
        return self.make('runs', name, {'report.json': dict(boards=[board], cases=cases)}, days)

    def states(self):
        return {i.label: i.state for i in clean.survey(Project.open(self.root))[0]}

    def call(self, *argv):
        out = io.StringIO()
        with Project.open(self.root).activate(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return clean.main(argv), out.getvalue()

    def test_a_panel_keeps_its_runs_and_its_newest_build(self):
        for name in ('r1', 'r10', 'r1-b'):
            self.run_dir(name)
        (self.root / 'panels/p.py').write_text("p.board('main', 'runs/r1/main/seed-1')")
        panel = dict(schema='pcbdc-panel/1', name='p', boards=[dict(source='/elsewhere/runs/r1-b/main/seed-1')])
        self.make('../output', 'p-old', {'panel.json': panel | dict(boards=[])})
        self.make('../output', 'p-new', {'panel.json': panel}, days=1)
        self.assertEqual(
            self.states(),
            {'runs/r1': 'kept', 'runs/r10': 'superseded', 'runs/r1-b': 'kept',
             '../output/p-old': 'superseded', '../output/p-new': 'kept'},
        )  # fmt: skip

    def test_by_default_the_newest_good_run_of_each_board_is_kept(self):
        self.config('')
        self.run_dir('a1', opens=(0,))
        self.run_dir('a2', opens=(0, 3), days=1)
        self.run_dir('a3', opens=(4, None), days=2)
        self.run_dir('b1', board='other', opens=(7,))
        kept = {k for k, v in self.states().items() if v == 'kept'}
        self.assertEqual(kept, {'runs/a2', 'runs/b1'})

    def test_patterns_recent_jobs_and_git_protect(self):
        self.config('current = "panels"\nkeep = ["runs/k*"]\nnewest = ["runs/*-stack"]')
        for name in ('k1', 'job', 'git', 'gone'):
            self.run_dir(name)
        self.make('runs', 'a-stack', {'x.glb': ''}, days=1)
        self.make('runs', 'b-stack', {'x.glb': ''})
        self.run_dir('fresh', days=10)
        job = self.root / '.bridge/jobs/1'
        job.mkdir(parents=True)
        (job / 'job.json').write_text(json.dumps(dict(args=['run', '--output', 'runs/job'])))
        (job / 'status.json').write_text('{"state": "running"}')
        subprocess.run(['git', 'init', '-q'], cwd=self.top, check=True)
        subprocess.run(['git', 'add', 'project/runs/git'], cwd=self.top, check=True)
        states = self.states()
        self.assertEqual({k for k, v in states.items() if v == 'superseded'}, {'runs/gone'})
        self.assertEqual(states['runs/b-stack'], 'unrecognised')
        (job / 'status.json').write_text('{"state": "cancelled", "finished": "2026-01-01 00:00:00"}')
        self.assertEqual(self.states()['runs/job'], 'superseded')

    def test_nothing_goes_without_delete_and_a_deletion_is_logged(self):
        gone, other = self.run_dir('gone', opens=(2, None)), self.make('runs', 'notes', {'mine.txt': 'x'})
        outside = self.make('..', 'outside', {'keep.txt': 'x'})
        (gone / 'link').symlink_to(outside)
        os.utime(gone / 'link', (OLD, OLD), follow_symlinks=False)
        os.utime(gone, (OLD, OLD))
        self.assertEqual(self.call()[0], 0)
        self.assertTrue(gone.exists())
        self.assertEqual(self.call('--delete')[0], 0)
        self.assertFalse(gone.exists())
        self.assertTrue(other.exists() and (outside / 'keep.txt').exists())
        self.assertIn('`runs/gone` (0 MB): main opens 2 -', (self.root / 'runs/cleaned.md').read_text())

    def test_the_table_of_panel_boards_protects(self):
        self.run_dir('r1'), self.run_dir('r2')
        (self.root / 'panels/boards.json').write_text('{"core": {"board": "main", "source": "runs/r2/main/seed-1"}}')
        self.assertEqual(self.states(), {'runs/r1': 'superseded', 'runs/r2': 'kept'})

    def test_named_directories(self):
        notes, used = self.make('runs', 'notes', {'mine.txt': 'x'}), self.run_dir('used')
        (self.root / 'panels/p.py').write_text("'runs/used/main'")
        self.assertEqual(self.call(str(used), str(notes), '--delete')[0], 2)
        self.assertEqual(self.call(str(self.root / 'boards'), '--delete')[0], 2)
        self.assertTrue(notes.exists() and used.exists())
        self.assertEqual(self.call(str(notes), '--delete')[0], 0)
        self.assertFalse(notes.exists())

    def test_a_root_must_not_hold_sources(self):
        for root in ('.', '..', 'boards', 'assets'):
            self.config(f'roots = ["{root}"]')
            self.assertEqual(self.call('--delete')[0], 2, root)


if __name__ == '__main__':
    unittest.main()
