# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Persistent evaluator children really join/cancel through the bridge."""

import json
import subprocess
import time
import unittest
from pathlib import Path

from tests import test_bridge_children as child_contracts
from tests.test_parallel_evaluation import HANDLER
from tests.support import requires_engine, requires_psutil

PARENT = """import sys
from pathlib import Path
from pcbdc.search.workers import EvaluatorPool
from pcbdc.compiler import write_bundle
from pcbdc.search import Action,Limits,Search
root=Path(__file__).resolve().parents[1];out=root/'batch-run'
s=Search(out,Limits(seconds=30,evaluations=4,beam=2),context=dict(bundle=str(out/'inputs/base')))
write_bundle('routing_fixture',out/'inputs/base',project=root)
width=4 if sys.argv[1]=='limited' else 2
s.workers=width;s.batch_executor=EvaluatorPool(out,project=root,script=root/'tools/evaluator.py',workers=width,bridge=True)
s.run(lambda a,b,c,d,i:Action('fresh',dict(index=i,hang=sys.argv[1]=='cancel')),
    lambda r:[sys.executable,str(root/'tools/evaluator.py'),'--evaluate',str(r)])
"""


@requires_engine
@requires_psutil
class ParallelBridgeContracts(unittest.TestCase):
    setUp = child_contracts.ChildJobContracts.setUp
    tearDown = child_contracts.ChildJobContracts.tearDown
    submit = child_contracts.ChildJobContracts.submit
    start = child_contracts.ChildJobContracts.start
    state = child_contracts.ChildJobContracts.state
    wait_worker = child_contracts.ChildJobContracts.wait_worker

    def prepare_parent(self):
        (self.project / 'tools/parent.py').write_text(PARENT)
        (self.project / 'tools/evaluator.py').write_text(HANDLER)

    def test_two_slots_run_persistent_children_and_join_before_parent_success(self):
        self.prepare_parent()
        parent = self.submit('run')
        self.start(2)
        self.wait_worker(40)
        self.assertEqual(
            self.state(parent)['state'], 'finished', (self.root / 'queue/jobs' / parent / 'output.log').read_text()
        )
        report = json.loads((self.project / 'batch-run/report.json').read_text())
        self.assertEqual(report['evaluations'], 4)
        self.assertEqual(len({r['bridge_job'] for r in report['ledger']}), 2)
        self.assertEqual(len({r['worker_pid'] for r in report['ledger']}), 2)
        self.assertTrue(all(self.state(r['bridge_job'])['state'] == 'finished' for r in report['ledger']))

    def test_queued_services_do_not_deadlock_ready_workers_when_width_exceeds_slots(self):
        self.prepare_parent()
        parent = self.submit('limited')
        self.start(2)
        self.wait_worker(40)
        self.assertEqual(
            self.state(parent)['state'], 'finished', (self.root / 'queue/jobs' / parent / 'output.log').read_text()
        )
        report = json.loads((self.project / 'batch-run/report.json').read_text())
        self.assertEqual(report['evaluations'], 4)
        self.assertLessEqual(len({r['worker_pid'] for r in report['ledger']}), 2)
        self.assertEqual(report['stop_reason'], 'evaluation-budget')

    def test_parent_cancel_terminates_persistent_workers(self):
        self.prepare_parent()
        parent = self.submit('cancel')
        self.start(2)
        end = time.monotonic() + 15
        while self.state(parent).get('state') != 'waiting-children':
            if time.monotonic() > end:
                self.fail((self.root / 'worker.log').read_text())
            time.sleep(0.1)
        subprocess.run([*self.command, 'cancel', parent], env=self.env, check=True, capture_output=True)
        self.wait_worker()
        self.assertEqual(self.state(parent)['state'], 'cancelled')
        children = list((self.root / 'queue/jobs' / parent / 'children').iterdir())
        self.assertEqual(len(children), 2)
        self.assertTrue(all(self.state(p.name)['state'] == 'cancelled' for p in children))
