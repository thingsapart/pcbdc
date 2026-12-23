# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SMAC learning, fresh trials, success durability and warm-start contracts."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcbdc.project import file_digest
from pcbdc.search import Limits, Search
from pcbdc.search.parameters import (
    ParameterOptimizer,
    SuccessArchive,
    checked_cost,
    configuration_space,
    verify_success,
)
from pcbdc.stages import save
from tests.support import requires_smac

SPEC = dict(
    version=1,
    parameters={
        'weight': dict(type='float', bounds=[0, 1], default=0.5),
        'enabled': dict(type='categorical', choices=[False, True], default=True),
        'conditional': dict(
            type='ordinal', choices=[1, 2, 3], default=2, active_unless=dict(parameter='enabled', value=False)
        ),
    },
)
BASE = dict(weight=0.5, enabled=True, conditional=2)


def state(directory, complete=True):
    directory = Path(directory)
    for name in ('catalog.json', 'board.kicad_pcb', 'board.pcst'):
        (directory / name).write_text(directory.name + name)
    return dict(
        directory=str(directory),
        catalog=str(directory / 'catalog.json'),
        board=str(directory / 'board.kicad_pcb'),
        checkpoint=str(directory / 'board.pcst'),
        board_sha256=file_digest(directory / 'board.kicad_pcb'),
        checkpoint_sha256=file_digest(directory / 'board.pcst'),
        identity=directory.name,
        diversity=directory.name,
        eligible=True,
        complete=complete,
        opens=0 if complete else 2,
        partition_gap=0 if complete else 2,
        score=[0, 0, 0] if complete else [0, 2, 2],
        physical_errors=0,
        dangling_copper=0,
        warnings=0,
        hard_passes=['routing-complete'] if complete else [],
        requirements=[dict(id='routing-complete', cls='hard', status='pass' if complete else 'fail')],
    )


class ParameterSearchContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='pcbdc-parameters-')
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def optimizer(self, output='run', **kwargs):
        path = self.root / output
        path.mkdir(exist_ok=True)
        return ParameterOptimizer(
            path, SPEC, BASE, dict(source='fixture-v1'), board='fixture', initial=2, seed_repeats=2, **kwargs
        )

    @requires_smac
    def test_smac_trains_and_races_seeds_without_copper(self):
        optimizer = self.optimizer()
        actions = []
        with patch.object(optimizer.optimizer._model, 'train', wraps=optimizer.optimizer._model.train) as train:
            for i in range(16):
                action = optimizer([], None, set(), None, i)
                self.assertEqual(action.kind, 'fresh')
                self.assertIsNone(action.parent)
                self.assertEqual(action.parameters['halos'], [])
                self.assertNotIn('source', action.parameters)
                json.dumps(action.parameters)  # ConfigSpace numpy scalars must be normalized
                actions.append(action)
                opens = round(10 * action.parameters['settings']['weight']) + 1
                optimizer.observe(
                    dict(wall_s=1, reason=None),
                    dict(eligible=True, complete=False, score=[0, opens, opens], opens=opens),
                )
            self.assertGreater(train.call_count, 0)
        configurations = [json.dumps(x['configuration'], sort_keys=True) for x in optimizer.history]
        self.assertLess(len(set(configurations)), len(configurations))  # repeat seeds, not only new settings
        seed_configs = {}
        for row in optimizer.history:
            seed_configs.setdefault(row['seed'], set()).add(json.dumps(row['configuration'], sort_keys=True))
            if not row['configuration']['enabled']:
                self.assertNotIn('conditional', row['configuration'])
        self.assertTrue(any(len(v) > 1 for v in seed_configs.values()))
        self.assertEqual(len({a.key for a in actions}), len(actions))

    @requires_smac
    def test_success_continues_and_survives_pruning_and_run_deletion(self):
        retained = self.root / 'retained'
        retained.mkdir()
        save(retained / 'manifest.json', dict(version=1, dependencies=[dict(id='unrelated', keep=True)]))
        archive = SuccessArchive(retained, 'fixture')
        output = self.root / 'run'

        def execute(command, *, directory, **kwargs):
            request = json.loads((directory / 'request.json').read_text())
            self.assertIsNone(request['action']['parent'])
            self.assertEqual(request['action']['kind'], 'fresh')
            (directory / 'worker.log').write_text('fixture')
            save(directory / 'result.json', dict(state=state(directory)))
            return dict(reason=None, returncode=0, wall_s=1, peak_bytes=1024)

        search = Search(
            output,
            Limits(seconds=None, evaluations=4, beam=1),
            executor=execute,
            stop_on_complete=False,
            preserve_incumbent_requirements=False,
        )
        optimizer = self.optimizer(archive=archive)
        search.on_result = optimizer.observe
        report = search.run(optimizer, lambda p: ['fixture'])
        self.assertEqual(report['evaluations'], 4)
        self.assertEqual(report['stop_reason'], 'evaluation-budget')
        self.assertTrue(all(row['success'] for row in report['ledger']))
        self.assertLessEqual(len(list((output / 'trials').iterdir())), 2)
        records = list((retained / 'search-successes/fixture').glob('*.json'))
        self.assertTrue(records)
        shutil.rmtree(output)
        self.assertEqual(sum(json.loads(p.read_text())['successful_attempts'] for p in records), 4)
        manifest = json.loads((retained / 'manifest.json').read_text())
        self.assertIn(dict(id='unrelated', keep=True), manifest['dependencies'])
        for dep in manifest['dependencies']:
            for f in dep.get('files', []):
                self.assertEqual(file_digest(retained / f['path']), f['sha256'])
        self.assertNotIn(str(output), ''.join(p.read_text() for p in records))

    @requires_smac
    def test_failed_repeat_does_not_erase_success_and_censoring_is_not_failure(self):
        archive = SuccessArchive(self.root / 'retained', 'fixture')
        optimizer = self.optimizer(archive=archive)
        optimizer([], None, set(), None, 0)
        folder = self.root / 'state'
        folder.mkdir()
        optimizer.observe(dict(reason=None, wall_s=2), state(folder))
        first = optimizer.history[0]
        failure = dict(
            first, id='failed-repeat', seed=123, success=False, opens=5, outcome='checked', model_status='SUCCESS'
        )
        history = [first, failure, dict(failure, id='censored', model_status=None)]
        path = archive.observe(optimizer.cohort, failure, history)
        archive.observe(optimizer.cohort, failure, history)
        record = json.loads((archive.root / path).read_text())
        self.assertEqual(record['attempt_count'], 2)
        self.assertEqual(record['successful_attempts'], 1)
        self.assertEqual(record['attempts'][0]['verification'], first['verification'])

    def test_success_requires_gates_and_exact_artifact_hashes(self):
        folder = self.root / 'state'
        folder.mkdir()
        s = state(folder)
        self.assertTrue(verify_success(s))
        self.assertLess(checked_cost(s, 900, 900), checked_cost(dict(s, opens=1), 0, 900))
        for key, value in [('physical_errors', 1), ('dangling_copper', 1), ('requirements', [])]:
            with self.assertRaises(ValueError):
                verify_success(dict(s, **{key: value}))
        Path(s['board']).write_text('changed')
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            verify_success(s)

    @requires_smac
    def test_warm_start_observations_and_identity_mismatch(self):
        first = self.optimizer()
        for i in range(5):
            first([], None, set(), None, i)
            first.observe(dict(reason=None, wall_s=1), dict(eligible=True, complete=False, opens=2, score=[0, 2, 2]))
        second = self.optimizer('resumed', resume=first.path)
        self.assertEqual(len(second.history), 5)
        self.assertEqual(second.optimizer.runhistory.finished, 5)
        action = second([], None, set(), None, 0)
        old = {
            (json.dumps(r['parameters']['settings'], sort_keys=True), r['placement_seed'], r['route_seed'])
            for r in first.history
        }
        self.assertNotIn(
            (
                json.dumps(action.parameters['settings'], sort_keys=True),
                action.parameters['placement_seed'],
                action.parameters['route_seed'],
            ),
            old,
        )
        history = json.loads(first.path.read_text())
        history['cohort']['source'] = 'different'
        save(first.path, history)
        with self.assertRaisesRegex(ValueError, 'identities do not match'):
            self.optimizer('bad-resume', resume=first.path)

    @requires_smac
    def test_cancellation_keeps_completed_successes(self):
        archive = SuccessArchive(self.root / 'retained', 'fixture')
        calls = []

        def execute(command, *, directory, **kwargs):
            calls.append(directory)
            if len(calls) == 3:
                raise KeyboardInterrupt()
            (directory / 'worker.log').write_text('fixture')
            save(directory / 'result.json', dict(state=state(directory)))
            return dict(reason=None, returncode=0, wall_s=1, peak_bytes=1024)

        search = Search(
            self.root / 'run', Limits(seconds=None, evaluations=None, beam=1), executor=execute, stop_on_complete=False
        )
        optimizer = self.optimizer(archive=archive)
        search.on_result = optimizer.observe
        with self.assertRaises(KeyboardInterrupt):
            search.run(optimizer, lambda p: ['fixture'])
        self.assertEqual(len(optimizer.history), 2)
        self.assertTrue(search.active)
        self.assertEqual(
            sum(json.loads(p.read_text())['successful_attempts'] for p in archive.directory.glob('*.json')), 2
        )

    @requires_smac
    def test_budget_censoring_and_archive_failure_preserve_history(self):
        optimizer = self.optimizer()
        optimizer([], None, set(), None, 0)
        optimizer.observe(dict(reason='time-budget', global_time_exhausted=True, wall_s=1), None)
        self.assertIsNone(optimizer.history[0]['model_status'])
        self.assertEqual(optimizer.optimizer.runhistory.finished, 0)
        archive = SuccessArchive(self.root / 'retained', 'fixture', max_bytes=1)
        second = self.optimizer('other', archive=archive)
        second([], None, set(), None, 0)
        folder = self.root / 'state'
        folder.mkdir()
        with self.assertRaisesRegex(RuntimeError, 'success preserved'):
            second.observe(dict(reason=None, wall_s=1), state(folder))
        self.assertTrue(list(archive.directory.glob('*.json')))
        self.assertTrue(json.loads(second.path.read_text())['observations'][0]['success'])


if __name__ == '__main__':
    unittest.main()
