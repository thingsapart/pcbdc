# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
from pathlib import Path
import tempfile
import unittest

from pcbdc.bridge import estimates


class EstimateContracts(unittest.TestCase):
    def test_complexity_counts_connections_area_and_layers(self):
        d = dict(
            components=[{}, {}],
            pads=[dict(net=0, size={'x': 400000, 'y': 700000}) for _ in range(4)],
            nets=[{'allowed_layers': 13}],
            outline={
                'vertices': [
                    {'x': 0, 'y': 0},
                    {'x': 10000000, 'y': 0},
                    {'x': 10000000, 'y': 10000000},
                    {'x': 0, 'y': 10000000},
                ]
            },
        )
        f = estimates.complexity(d)
        self.assertEqual(f['connections'], 3)
        self.assertEqual(f['area_mm2'], 100)
        self.assertEqual(f['routing_layers'], 3)
        self.assertEqual(f['fine_pad_fraction'], 1)

    def test_decay_changes_prediction_and_old_samples_are_deleted(self):
        now = 100 * 86400
        f = dict(family='route:fresh', project='/project', board='board', work=100)
        samples = [
            dict(id='recent', ended=now - 86400, seconds=100, **f),
            dict(id='old', ended=now - 60 * 86400, seconds=1000, **f),
            dict(id='expired', ended=now - 91 * 86400, seconds=10000, **f),
        ]
        prediction = estimates.predict(f, samples, now=now)
        self.assertLess(prediction['seconds'], 150)
        self.assertEqual(prediction['samples'], 2)
        self.assertEqual([s['id'] for s in estimates.prune(samples, now)], ['recent', 'old'])
        self.assertEqual(
            len(estimates.prune([dict(samples[0], id=str(i), ended=now - i) for i in range(300)], now)), 256
        )

    def test_board_workload_scales_but_other_job_types_do_not_mix(self):
        now = 1000
        f = dict(family='route:fresh', project='/p', board='a', work=100)
        samples = [
            dict(id='a', ended=999, seconds=100, **f),
            dict(id='unrelated', ended=999, seconds=10000, **dict(f, family='build:job')),
        ]
        prediction = estimates.predict(dict(f, board='b', work=400), samples, now=now)
        self.assertGreater(prediction['seconds'], 100)
        self.assertLess(prediction['seconds'], 400)
        self.assertEqual(prediction['samples'], 1)
        self.assertLess(prediction['lower_s'], prediction['seconds'])
        self.assertGreater(prediction['upper_s'], prediction['seconds'])

    def test_same_board_measurements_take_precedence_over_transfer_prior(self):
        f = dict(family='route:fresh', project='/p', board='core', work=100)
        samples = [
            dict(id='a', ended=99, seconds=150, **f),
            dict(id='b', ended=99, seconds=150, **f),
            dict(id='other', ended=99, seconds=20, **dict(f, board='other', work=90)),
        ]
        result = estimates.predict(f, samples, now=100)
        self.assertAlmostEqual(result['seconds'], 150)
        self.assertEqual(result['samples'], 2)

    def test_workload_exponent_learns_from_distinct_completed_designs(self):
        feature = dict(family='route:fresh', project='/p', board='target', work=200)
        samples = [
            dict(id=str(i), ended=99, seconds=work**1.2, family='route:fresh', project='/p', board=str(work), work=work)
            for i, work in enumerate([10, 20, 50, 100, 150, 300])
        ]
        result = estimates.predict(feature, samples, now=100)
        self.assertGreater(result['workload_exponent'], 0.6)
        self.assertLessEqual(result['workload_exponent'], 1.5)

    def test_refresh_prunes_cache_and_does_not_learn_cancelled_partial_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / 'jobs'
            jobs.mkdir()
            cache = root / 'estimates.json'
            now = 10000000
            cache.write_text(
                json.dumps(dict(samples=[dict(id='expired', ended=now - 100 * 86400, seconds=100, family='x')]))
            )
            for name, state in [('good', 'finished'), ('partial', 'cancelled')]:
                p = jobs / name
                p.mkdir()
                (p / 'job.json').write_text(json.dumps(dict(target='tools/route.py', args=[])))
                (p / 'status.json').write_text(
                    json.dumps(dict(state=state, returncode=0, finished_epoch=now - 1, elapsed_s=12))
                )
            data = estimates.refresh(jobs, cache, now)
            self.assertEqual([s['id'] for s in data['samples']], ['good'])
            self.assertNotIn('expired', cache.read_text())
            (jobs / 'good/status.json').unlink()
            self.assertEqual(len(estimates.refresh(jobs, cache, now + 1)['samples']), 1)

    def test_completed_evicted_trial_still_has_board_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / 'run'
            (run / 'inputs/base').mkdir(parents=True)
            design = dict(
                components=[{}], pads=[dict(net=0, size={'x': 1000000, 'y': 1000000})], nets=[dict(allowed_layers=1)]
            )
            (run / 'inputs/base/design.json').write_text(json.dumps(design))
            (run / 'report.json').write_text(
                json.dumps(dict(ledger=[dict(index=1, kind='fresh', parameters={'board': 'fixture', 'settings': {}})]))
            )
            f = estimates.features(
                dict(
                    project=str(root),
                    target='project-tools/search.py',
                    args=['--evaluate', str(run / 'trials/0001/request.json')],
                )
            )
            self.assertEqual(f['family'], 'search.py:fresh')
            self.assertEqual(f['board'], 'fixture')
            self.assertEqual(f['complexity']['pads'], 1)

    def test_search_forecast_respects_explicit_time_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'run').mkdir()
            (root / 'jobs').mkdir()
            (root / 'run/report.json').write_text(
                json.dumps(
                    dict(
                        kind='bounded-checked-board-search',
                        limits={'evaluations': 100, 'seconds': 1000},
                        evaluations=2,
                        ledger=[dict(returncode=0, evaluation_s=200), dict(returncode=0, evaluation_s=200)],
                    )
                )
            )
            result = estimates.estimate(
                dict(project=str(root), coordinator=True, args=['--output', 'run']),
                dict(run_started_epoch=100),
                root / 'jobs',
                root / 'cache.json',
                now=200,
            )
            self.assertLessEqual(result['seconds'], 1000)
            self.assertLessEqual(result['upper_s'], 1000)

    def test_overrun_display_has_no_zero_second_promise(self):
        from pcbdc.bridge.bridge import estimate_text

        eta, description = estimate_text(dict(seconds=100, lower_s=80, upper_s=130, samples=3), 110)
        self.assertIsNone(eta)
        self.assertIn('remaining uncertain', description)

    def test_until_cancel_search_has_no_finite_finish_estimate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'run').mkdir()
            (root / 'jobs').mkdir()
            (root / 'run/report.json').write_text(
                json.dumps(dict(kind='bounded-checked-board-search', limits={'evaluations': None}, ledger=[]))
            )
            estimate = estimates.estimate(
                dict(project=str(root), coordinator=True, args=['--output', 'run']),
                {},
                root / 'jobs',
                root / 'cache.json',
                now=100,
            )
            self.assertIsNone(estimate)


if __name__ == '__main__':
    unittest.main()
