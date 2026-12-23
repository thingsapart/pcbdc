# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real process isolation, bounded scheduling, pending trials and cache invalidation."""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

from pcbdc.compiler import write_bundle
from pcbdc.engine import Database, DatabasePool
from pcbdc.search import Action, Limits, Search
from pcbdc.search.parameters import ParameterOptimizer
from pcbdc.search.workers import EvaluatorPool
from tests.support import requires_engine, requires_psutil, requires_smac

PROJECT = Path(__file__).resolve().parent / 'project'
SPEC = dict(version=1, parameters={'weight': dict(type='float', bounds=[0.0, 1.0], default=0.5)})

HANDLER = """from dataclasses import dataclass
@dataclass
class ImportContract:
 value:int=1
import json,time,os
from pathlib import Path
from pcbdc.stages import save
from pcbdc.engine import open_database

def evaluate(r):
 d=Path(r['directory']);p=r['action']['parameters'];n=p['index']
 if p.get('hang'):time.sleep(60)
 if p.get('fail'):raise RuntimeError('deliberate rejected evaluation')
 with open_database(r['context']['bundle']) as db,db.candidate() as c:
  c.route(seconds=5,expansions=100000,predicates=1000000,seed=n)
  c.save(d/'board.pcst');physical=c.report()['physical_digest']
  copper=[x.dictionary() for x in c.copper()]
 # Reverse completion order, but deterministic controller observation order.
 time.sleep(.2 if n%2==0 else .03)
 for name in ('catalog.json','board.kicad_pcb'):(d/name).write_text('{}')
 s=dict(directory=str(d),catalog=str(d/'catalog.json'),board=str(d/'board.kicad_pcb'),checkpoint=str(d/'board.pcst'),
 identity=str(n),diversity=str(n),eligible=True,complete=False,opens=n+1,partition_gap=n+1,
 score=[0,n+1,n+1],hard_passes=['power'],pid=os.getpid(),physical_digest=physical,copper=copper)
 save(d/'result.json',dict(state=s))
"""


@requires_engine
@requires_psutil
class ParallelContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='pcbdc-parallel-')
        self.root = Path(self.temp.name)
        self.script = self.root / 'evaluator.py'
        self.script.write_text(HANDLER)
        write_bundle('routing_fixture', self.root / 'bundle', project=PROJECT)

    def tearDown(self):
        self.temp.cleanup()

    def search(
        self, width, evaluations, *, propose=None, seconds=20, action_seconds=10, disk=10_000_000, memory=2 * 1024**3
    ):
        out = self.root / f'run-{width}-{evaluations}-{seconds}'
        search = Search(
            out,
            Limits(seconds=seconds, evaluations=evaluations, beam=2, disk_bytes=disk, action_seconds=action_seconds),
            workers=width,
            batch_executor=EvaluatorPool(
                out, project=self.root, script=self.script, workers=width, memory_bytes=memory
            ),
            context=dict(bundle=str(self.root / 'bundle')),
            stop_on_complete=False,
        )
        observed = []

        def observed_result(entry, state):
            observed.append(entry['index'])
            if state:
                entry['fixture_physical_digest'] = state['physical_digest']
                entry['fixture_copper'] = state['copper']

        search.on_result = observed_result
        report = search.run(
            propose or (lambda a, b, c, d, i: Action('fresh', dict(index=i))),
            lambda request: [sys.executable, str(self.script), '--evaluate', str(request)],
        )
        return search, report, observed

    def test_parallel_results_are_ordered_and_workers_reuse_native_databases(self):
        search, report, observed = self.search(2, 6)
        self.assertEqual(observed, list(range(1, 7)))
        self.assertEqual(report['stop_reason'], 'evaluation-budget')
        self.assertEqual(report['evaluations'], 6)
        pids = [r['worker_pid'] for r in report['ledger']]
        self.assertEqual(len(set(pids)), 2)
        self.assertTrue(all(pids.count(pid) >= 2 for pid in set(pids)))
        self.assertGreaterEqual(max(r['worker_cache']['database_hits'] for r in report['ledger']), 2)
        self.assertEqual(len(list(search.trials.iterdir())), 2)
        self.assertFalse(report['active_trials'])
        # The same work in serial and parallel produces exactly the same native states.
        _, serial, _ = self.search(1, 2)
        for a, b in zip(report['ledger'], serial['ledger']):
            self.assertEqual(a['fixture_physical_digest'], b['fixture_physical_digest'])
            self.assertEqual(a['fixture_copper'], b['fixture_copper'])

    def test_action_timeout_and_worker_failure_do_not_poison_other_trials(self):
        def propose(a, b, c, d, i):
            return Action('fresh', dict(index=i, hang=i == 0, fail=i == 2))

        _, report, observed = self.search(2, 4, propose=propose, action_seconds=1)
        self.assertEqual(observed, [1, 2, 3, 4])
        self.assertEqual(report['ledger'][0]['reason'], 'time-budget')
        self.assertNotEqual(report['ledger'][2]['returncode'], 0)
        self.assertEqual(report['ledger'][3]['returncode'], 0)
        self.assertEqual(report['best']['opens'], 2)

    def test_global_deadline_cancels_all_workers_and_records_every_dispatch(self):
        _, report, _ = self.search(
            2,
            4,
            seconds=0.5,
            action_seconds=20,
            propose=lambda a, b, c, d, i: Action('fresh', dict(index=i, hang=True)),
        )
        self.assertEqual(report['stop_reason'], 'time-budget')
        self.assertEqual(report['evaluations'], 2)
        self.assertTrue(all(e.get('global_time_exhausted') for e in report['ledger']))

    def test_memory_budget_cancels_workers_without_promoting_unfinished_states(self):
        _, report, _ = self.search(
            2, 4, memory=1024, propose=lambda a, b, c, d, i: Action('fresh', dict(index=i, hang=True))
        )
        self.assertEqual(report['stop_reason'], 'memory-budget')
        self.assertIsNone(report['best'])
        self.assertTrue(all(row['reason'] == 'memory-budget' for row in report['ledger']))

    def test_service_start_failure_is_reported_and_does_not_spin_or_promote_a_state(self):
        self.script.write_text("raise RuntimeError('broken project evaluator import')")
        _, report, _ = self.search(2, 4)
        self.assertEqual(report['stop_reason'], 'worker-start-failed')
        self.assertEqual(report['evaluations'], 2)
        self.assertIsNone(report['best'])
        self.assertTrue(any('broken project evaluator import' in row['log_tail'] for row in report['ledger']))

    def test_database_cache_rejects_changed_input_bytes_and_never_closes_an_active_borrow(self):
        write_bundle('bundle_fixture', self.root / 'other', project=PROJECT)
        pool = DatabasePool(1)
        with pool.open(self.root / 'bundle') as db:
            with db.candidate() as c:
                with pool.open(self.root / 'other') as other:
                    self.assertIsNot(db, other)
                c.report()  # nested borrowing could not evict the active native database
        with pool.open(self.root / 'bundle') as again:
            self.assertIs(db, again)
        path = self.root / 'bundle/design.json'
        path.write_text(path.read_text() + ' ')
        with self.assertRaisesRegex(ValueError, 'changed'):
            with pool.open(self.root / 'bundle'):
                pass
        self.assertFalse(pool.active)
        pool.close()

    def test_cached_checkpoint_forks_preserve_the_original_state(self):
        pool = DatabasePool(2)
        with pool.open(self.root / 'bundle') as db:
            with db.candidate() as initial:
                initial.route(seconds=1, predicates=1)
                initial.save(self.root / 'initial.pcst')
                physical = initial.report()['physical_digest']
            with pool.candidate(db, self.root / 'initial.pcst') as child:
                child.route(seconds=5, expansions=1000000, predicates=20000000)
                self.assertNotEqual(child.report()['physical_digest'], physical)
            with pool.candidate(db, self.root / 'initial.pcst') as second:
                self.assertEqual(second.report()['physical_digest'], physical)
            self.assertEqual(pool.stats()['candidate_forks'], 2)
        pool.close()

    @requires_smac
    def test_smac_multiple_pending_trials_observe_out_of_order_without_mixing_seeds(self):
        out = self.root / 'optimizer'
        out.mkdir()
        optimizer = ParameterOptimizer(
            out, SPEC, {}, dict(source='fixture'), board='fixture', initial=4, seed_repeats=3
        )
        actions = []
        for i in range(4):
            action = optimizer([], None, set(), None, i)
            if action is None:
                break
            actions.append(action)
        self.assertGreaterEqual(len(actions), 2)
        self.assertEqual(len({a.key for a in actions}), len(actions))
        self.assertEqual(len(optimizer.pending_trials), len(actions))
        for action in reversed(actions):
            optimizer.observe(
                dict(key=action.key, reason=None, wall_s=1),
                dict(eligible=True, complete=False, score=[0, 1, 1], opens=1),
            )
        self.assertFalse(optimizer.pending_trials)
        self.assertEqual(
            [r['placement_seed'] for r in optimizer.history],
            [a.parameters['placement_seed'] for a in reversed(actions)],
        )
        for batch in range(5):
            actions = []
            for i in range(4):
                action = optimizer([], None, set(), None, i)
                if action is None:
                    break
                actions.append(action)
            self.assertTrue(actions)
            for action in reversed(actions):
                optimizer.observe(
                    dict(key=action.key, reason=None, wall_s=1),
                    dict(eligible=True, complete=False, score=[0, 2, 2], opens=2),
                )
        self.assertFalse(optimizer.pending_trials)


if __name__ == '__main__':
    unittest.main()
