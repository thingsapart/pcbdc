# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared-pool ownership, weighted dispatch, ordered results and bounded artifacts."""

import json
import tempfile
import unittest
from pathlib import Path

from pcbdc.search import Limits, Search
from pcbdc.search.parameters import ParameterOptimizer
from pcbdc.search.seeds import SeedPolicy, SeedSearch
from pcbdc.stages import save
from tests.support import requires_smac

SPEC = dict(version=1, parameters={'weight': dict(type='float', bounds=[0, 1], default=0.5)})


class Pool:
    width = 2
    last_stop_reason = None

    def __init__(self, reason=None, fail=False):
        self.batches = []
        self.closed = False
        self.reason = reason
        self.fail = fail

    def __call__(self, tasks, **kw):
        self.batches.append(tasks)
        if self.fail:
            raise RuntimeError('Supervision failure')
        # Finish second candidate first; return results in proposal order.
        for task in reversed(tasks):
            d = Path(task['directory'])
            request = json.loads((d / 'request.json').read_text())
            assert request['action']['kind'] == 'fresh' and request['action']['parent'] is None
            for name in ('catalog.json', 'board.kicad_pcb', 'board.pcst', 'worker.log'):
                (d / name).write_text('fixture')
            state = dict(
                directory=str(d),
                catalog=str(d / 'catalog.json'),
                board=str(d / 'board.kicad_pcb'),
                checkpoint=str(d / 'board.pcst'),
                identity=str(d),
                diversity='fixture',
                eligible=True,
                complete=False,
                opens=2,
                partition_gap=2,
                score=[0, 2, 2],
                hard_passes=[],
            )
            save(d / 'result.json', dict(state=state, metrics={}))
        self.last_stop_reason = self.reason
        return [
            dict(reason=self.reason, returncode=0 if not self.reason else 1, wall_s=1, evaluation_s=10, peak_bytes=1000)
            for _ in tasks
        ]

    def close(self):
        self.closed = True


@requires_smac
class SeedSearchContracts(unittest.TestCase):
    def run_search(self, tmp, *, weights=None, evaluations=12, pool=None):
        root = Search(
            Path(tmp) / 'run',
            Limits(seconds=30, evaluations=evaluations, disk_bytes=4_000_000),
            context={'strategy': 'dual'},
        )
        made = []

        def factory(name):
            def create(path):
                made.append(name)
                return ParameterOptimizer(
                    path,
                    SPEC,
                    dict(weight=0.5),
                    dict(source='fixture'),
                    board='fixture',
                    track=name,
                    initial=2,
                    seed_repeats=1,
                )

            return create

        pool = pool or Pool()
        controller = SeedSearch(
            root,
            {n: factory(n) for n in ('smac', 'guided')},
            weights or dict(smac=1, guided=1),
            pool,
            lambda request: ['python', 'fixture.py', '--evaluate', str(request)],
            policy=SeedPolicy(interval=1, max_seeds=8),
        )
        return controller, pool, made

    def test_shared_pool_order_tracks_seed_repeats_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, pool, made = self.run_search(tmp)
            report = c.run()
            self.assertEqual(made, ['smac', 'guided'])
            self.assertTrue(pool.closed)
            self.assertEqual(report['evaluations'], 12)
            self.assertEqual([r['index'] for r in report['ledger']], list(range(1, 13)))
            self.assertEqual(set(r['track'] for r in report['ledger']), {'smac', 'guided'})
            self.assertTrue(any(r['proposal'].get('seed_reason') == 'seed_race' for r in report['ledger']))
            self.assertTrue(any(r['proposal'].get('seed_reason') == 'validation' for r in report['ledger']))
            self.assertEqual(sum(t['compute_s'] for t in report['context']['tracks'].values()), 120)
            for name, model in c.optimizers.items():
                self.assertEqual(len(model.pending_trials), 0)
                validation = [r for r in model.history if not r['model_training']]
                self.assertTrue(validation)
                self.assertEqual(model.optimizer.runhistory.finished, len(model.history) - len(validation))
                self.assertTrue(Path(c.tracks[name].best['board']).exists())
                self.assertFalse(c.tracks[name].inflight)
                self.assertLessEqual(len(list(c.tracks[name].trials.iterdir())), 1)

    def test_zero_disables_track_but_other_track_can_fill_both_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, pool, made = self.run_search(tmp, weights=dict(smac=0, guided=1), evaluations=4)
            report = c.run()
            self.assertEqual(made, ['guided'])
            self.assertEqual([len(b) for b in pool.batches], [2, 2])
            self.assertEqual(set(r['track'] for r in report['ledger']), {'guided'})

    def test_weights_allocate_measured_slot_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, pool, made = self.run_search(tmp, weights=dict(smac=1, guided=3), evaluations=20)
            r = c.run()
            tracks = r['context']['tracks']
            self.assertLessEqual(abs(tracks['guided']['compute_s'] - 3 * tracks['smac']['compute_s']), 20)

    def test_shared_memory_stop_censors_both_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, pool, _ = self.run_search(tmp, pool=Pool(reason='memory-budget'))
            r = c.run()
            self.assertEqual(r['stop_reason'], 'memory-budget')
            self.assertEqual(r['evaluations'], 2)
            for m in c.optimizers.values():
                self.assertIsNone(m.history[0]['model_status'])

    def test_uncertain_supervision_retains_inflight_artifacts_and_pending_origins(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, pool, _ = self.run_search(tmp, pool=Pool(fail=True))
            with self.assertRaises(RuntimeError):
                c.run()
            self.assertTrue(pool.closed)
            for search in c.tracks.values():
                self.assertTrue(search.inflight)
                self.assertTrue(all(Path(i['directory']).exists() for i in search.inflight.values()))
            for m in c.optimizers.values():
                self.assertTrue(all(p['proposal']['status'] == 'interrupted' for p, _ in m.pending_trials.values()))


if __name__ == '__main__':
    unittest.main()
