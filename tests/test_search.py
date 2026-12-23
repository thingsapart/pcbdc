# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Search safety contracts: verified ranking, retention, budgets and cancellation."""

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from pcbdc.search import Action, Limits, Search, checked_metrics, choose_beam, run_bounded, signal_group


class SearchContracts(unittest.TestCase):
    def test_empty_group_permission_race_does_not_hide_live_cancellation_error(self):
        from unittest.mock import Mock, patch

        process = Mock(pid=123)
        with patch('pcbdc.search.search.os.killpg', side_effect=PermissionError):
            process.poll.return_value = 0
            signal_group(process, 15)
            process.poll.return_value = None
            with self.assertRaises(PermissionError):
                signal_group(process, 15)

    def test_checked_metrics_never_trade_hard_failures_for_opens(self):
        row = dict(
            accepted=True,
            physical=dict(ok=True),
            agreement=dict(agree=True),
            dangling_copper=0,
            check=dict(
                rules_verified=True,
                planes_verified=True,
                missing_connection_records=3,
                connectivity=dict(groups=[dict(net=1, pads=[0]), dict(net=1, pads=[1]), dict(net=2, pads=[2])]),
                requirements=[
                    dict(id='routing-complete', cls='hard', status='fail'),
                    dict(id='power', cls='hard', status='pass'),
                ],
            ),
        )
        metrics = checked_metrics(row)
        self.assertTrue(metrics['eligible'])
        self.assertEqual(metrics['score'], [0, 1, 3])  # partitions != DRC record count
        self.assertFalse(metrics['complete'])
        zero = copy.deepcopy(row)
        zero['check'].update(missing_connection_records=0, connectivity=dict(groups=[dict(net=1, pads=[0, 1])]))
        zero['check']['requirements'][0]['status'] = 'pass'
        self.assertTrue(checked_metrics(zero)['complete'])
        zero['check']['requirements'][1]['status'] = 'unsupported'
        self.assertFalse(checked_metrics(zero)['complete'])
        self.assertFalse(checked_metrics(zero, parent_passes=['power'])['eligible'])
        zero['check']['requirements'][1]['status'] = 'fail'
        self.assertFalse(checked_metrics(zero)['eligible'])
        row['dangling_copper'] = 1
        self.assertFalse(checked_metrics(row)['eligible'])

    def test_diverse_beam_and_exact_dedup_are_separate(self):
        def state(identity, diversity, opens):
            return dict(identity=identity, diversity=diversity, score=[0, opens, opens])

        a, b, c = state('a', 'same', 1), state('b', 'same', 2), state('c', 'different', 4)
        self.assertEqual(choose_beam([b, a, c, a], 2), [a, c])
        self.assertEqual(choose_beam([b, a, c, a], 3), [a, c, b])

    def test_timeout_kills_checker_descendant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / 'hang.py'
            # Child would create this marker after parent timeout if orphaned.
            child = 'import time,pathlib;time.sleep(1.5);pathlib.Path(%r).touch()' % str(root / 'escaped')
            script.write_text(
                'import subprocess,sys,time\nsubprocess.Popen([sys.executable,"-c",'
                + repr(child)
                + '])\ntime.sleep(60)\n'
            )
            result = run_bounded(
                [sys.executable, str(script)],
                directory=root / 'job',
                root=root,
                deadline=time.monotonic() + 0.35,
                disk_bytes=1000000,
            )
            self.assertEqual(result['reason'], 'time-budget')
            time.sleep(1.5)
            self.assertFalse((root / 'escaped').exists())

    def test_disk_limit_and_invalid_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = run_bounded(
                [sys.executable, '-c', 'print("x"*100000)'],
                directory=root / 'job',
                root=root,
                deadline=time.monotonic() + 5,
                disk_bytes=4096,
            )
            self.assertEqual(result['reason'], 'disk-budget')
        for value in (float('nan'), float('inf'), 0, -1):
            with self.assertRaises(ValueError):
                Limits(seconds=value)

    def test_finished_evaluator_still_reaps_live_checker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = 'import time,pathlib;time.sleep(1.5);pathlib.Path(%r).touch()' % str(root / 'escaped')
            command = 'import subprocess,sys\nsubprocess.Popen([sys.executable,"-c",' + repr(child) + '])\n'
            result = run_bounded(
                [sys.executable, '-c', command],
                directory=root / 'job',
                root=root,
                deadline=time.monotonic() + 5,
                disk_bytes=1000000,
            )
            self.assertEqual(result['returncode'], 0)
            time.sleep(1.5)
            self.assertFalse((root / 'escaped').exists())

    def test_incumbent_survives_failed_children_and_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / 'evaluate.py'
            script.write_text("""import json,sys
from pathlib import Path
r=json.loads(Path(sys.argv[1]).read_text()); d=Path(r['directory']); n=r['action']['parameters']['index']
if n==2: raise SystemExit(7)
for name in ('catalog.json','board.kicad_pcb','board.pcst'): (d/name).write_text('{}')
s=dict(directory=str(d),catalog=str(d/'catalog.json'),board=str(d/'board.kicad_pcb'),checkpoint=str(d/'board.pcst'),
 identity=str(n),diversity=str(n),eligible=True,complete=False,opens=n+1,partition_gap=n+1,score=[0,n+1,n+1],hard_passes=['power'])
(d/'result.json').write_text(json.dumps(dict(state=s)))
""")
            search = Search(root / 'run', Limits(seconds=20, evaluations=4, beam=2, disk_bytes=1000000))

            def propose(beam, best, seen, rng, index):
                return Action('fresh', dict(index=index))

            report = search.run(propose, lambda request: [sys.executable, str(script), str(request)])
            self.assertEqual(report['stop_reason'], 'evaluation-budget')
            self.assertEqual(report['best']['opens'], 1)
            self.assertEqual(len(report['ledger']), 4)
            self.assertEqual(report['ledger'][2]['returncode'], 7)
            self.assertEqual(len(list(search.trials.iterdir())), 2)
            self.assertTrue(Path(report['best']['board']).exists())
            # A trial symlink must never allow pruning its external target.
            sentinel = root / 'do-not-delete'
            sentinel.mkdir()
            (sentinel / 'value').write_text('keep')
            (search.trials / 'external').symlink_to(sentinel, target_is_directory=True)
            search.prune()
            self.assertEqual((sentinel / 'value').read_text(), 'keep')

    def test_action_identity_ignores_artifact_location_but_includes_context(self):
        a = Action('repair', dict(seed=4), dict(identity='board-state', directory='/old'))
        b = Action('repair', dict(seed=4), dict(identity='board-state', directory='/new'))
        self.assertEqual(a.key, b.key)
        self.assertNotEqual(a.key, Action('repair', dict(seed=5), b.parent).key)

    def test_supervisor_failure_preserves_potentially_active_directory(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            search = Search(Path(tmp) / 'run', Limits(evaluations=1))
            with patch.object(search, 'execute', side_effect=PermissionError('cannot supervise')):
                with self.assertRaises(PermissionError):
                    search.run(lambda *args: Action('fresh', {}), lambda request: [])
            report = json.loads((search.output / 'report.json').read_text())
            self.assertEqual(report['stop_reason'], 'interrupted-or-error')
            self.assertTrue((Path(report['active']['directory']) / 'request.json').exists())


if __name__ == '__main__':
    unittest.main()
