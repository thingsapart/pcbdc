# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pruning finished bridge jobs: age, the newest kept, job trees and active jobs."""

import contextlib
import io
import os
from pathlib import Path
import tempfile
import time
import unittest

from pcbdc.bridge import bridge

DAY = 86400


class PruneTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.saved = bridge.BRIDGE
        self.addCleanup(bridge.use_queue, self.saved)
        bridge.use_queue(Path(self.temporary.name))
        bridge.JOBS.mkdir()
        for path in (bridge.BRIDGE, bridge.JOBS):  # the queue must be owner-only without --shared
            os.chmod(path, 0o700)
        self.now = time.time()

    def job(self, job_id: str, state: str, days_ago: float, parent: str | None = None) -> None:
        directory = bridge.JOBS / job_id
        directory.mkdir()
        bridge.write_json(directory / 'job.json', dict(id=job_id, parent=parent))
        bridge.write_json(directory / 'status.json', dict(id=job_id, state=state,
                                                          finished=bridge.stamp(self.now - days_ago * DAY)))
        (directory / 'output.log').write_text('x' * 100)
        if parent:
            (bridge.JOBS / parent / 'children').mkdir(exist_ok=True)
            (bridge.JOBS / parent / 'children' / job_id).touch()

    def test_age_and_newest_kept(self) -> None:
        for i, days in enumerate((30, 20, 10, 1)):
            self.job(f'2026010{i}-old{i}', 'finished', days)
        self.assertEqual(bridge.prunable(14, 0, self.now), [['20260101-old1'], ['20260100-old0']])
        self.assertEqual(bridge.prunable(14, 3, self.now), [['20260100-old0']])  # the 3 newest stay whatever their age
        self.assertEqual(bridge.prunable(14, 4, self.now), [])

    def test_active_and_detached_jobs_stay(self) -> None:
        self.job('20260100-run', 'running', 30)
        self.job('20260101-det', 'detached', 30)
        self.job('20260102-bad', 'failed', 30)
        (bridge.JOBS / '20260103-claim').mkdir()  # claimed, no status yet
        self.assertEqual(bridge.prunable(14, 0, self.now), [['20260102-bad']])

    def test_trees_go_together(self) -> None:
        self.job('20260100-coord', 'finished', 30)
        self.job('20260100-child', 'finished', 30, parent='20260100-coord')
        self.job('20260200-coord', 'finished', 30)
        self.job('20260200-child', 'running', 30, parent='20260200-coord')
        self.job('20260300-coord', 'finished', 30)
        self.job('20260300-child', 'finished', 2, parent='20260300-coord')  # a recent child keeps its tree
        trees = bridge.prunable(14, 0, self.now)
        self.assertEqual(trees, [['20260100-coord', '20260100-child']])
        count, size = bridge.remove_jobs(trees)
        self.assertEqual((count, size >= 200), (2, True))
        self.assertEqual(sorted(p.name for p in bridge.JOBS.iterdir()),
                         ['20260200-child', '20260200-coord', '20260300-child', '20260300-coord'])

    def test_command_line(self) -> None:
        self.job('20260100-old', 'finished', 30)
        self.job('20260101-new', 'finished', 1)
        args = ['prune', '--dir', str(bridge.BRIDGE), '--days', '14', '--keep', '0']
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(bridge.main([*args, '--dry-run']), 0)
        self.assertIn('would remove 1 job', out.getvalue())
        self.assertTrue((bridge.JOBS / '20260100-old').exists())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bridge.main(args), 0)
        self.assertEqual([p.name for p in bridge.JOBS.iterdir()], ['20260101-new'])
        self.assertEqual(bridge.forward(bridge.parser().parse_args(args)),
                         ['prune', '--days', 14.0, '--keep', 0])


if __name__ == '__main__':
    unittest.main()
