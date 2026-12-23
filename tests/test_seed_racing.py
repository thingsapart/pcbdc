# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Seed identity, shared panels, progressive effort and held-out model isolation."""

import json
import tempfile
import unittest
from pathlib import Path

from pcbdc.search.parameters import ParameterOptimizer, seed_pair
from pcbdc.search.seeds import SeedPolicy, SeedRacer
from tests.support import requires_smac

SPEC = dict(version=1, parameters={'weight': dict(type='ordinal', choices=[1, 2, 3, 4], default=2)})


@requires_smac
class SeedContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.model = ParameterOptimizer(
            self.root, SPEC, dict(weight=2), dict(source='fixture'), board='fixture', initial=2, seed_repeats=2
        )

    def tearDown(self):
        self.tmp.cleanup()

    def observe(self, action, opens=4, reason=None):
        self.model.observe(
            dict(key=action.key, wall_s=1, evaluation_s=1, reason=reason),
            dict(eligible=True, complete=False, score=[0, opens, opens], opens=opens) if reason is None else None,
        )

    def initial(self, opens=4):
        a = self.model([], None, set(), None, 0)
        self.observe(a, opens)
        return self.model.history[-1]

    def test_replications_preserve_origin_and_multiple_pending_identity(self):
        parent = self.initial()
        a = self.model.replicate(parent['configuration'], 101, 'seed_race')
        b = self.model.replicate(parent['configuration'], 102, 'seed_race')
        self.observe(b, 3)
        self.observe(a, 1)
        self.assertEqual(self.model.history[-1]['seed'], 101)
        self.assertEqual(self.model.history[-2]['seed'], 102)
        self.assertEqual(
            self.model.history[-1]['proposal']['configuration_origin'], parent['proposal']['configuration_origin']
        )
        self.assertEqual(self.model.history[-1]['proposal']['source'], 'seed_scheduler')
        self.assertIsNone(a.parent)
        self.assertEqual((a.parameters['placement_seed'], a.parameters['route_seed']), seed_pair(101))
        with self.assertRaises(ValueError):
            self.model.replicate(parent['configuration'], 101, 'seed_race')

    def test_validation_not_trained_even_on_warm_start_or_used_as_contender(self):
        parent = self.initial()
        before = self.model.optimizer.runhistory.finished
        a = self.model.replicate(parent['configuration'], 2**40 + 7, 'validation')
        self.observe(a, 1)
        self.assertFalse(self.model.history[-1]['model_training'])
        self.assertEqual(self.model.optimizer.runhistory.finished, before)
        racer = SeedRacer(self.model, SeedPolicy(interval=1))
        self.assertEqual(len(racer.groups()[0]['rows']), 1)
        history = self.root / 'optimizer-history.json'
        other = self.root / 'warm'
        other.mkdir()
        resumed = ParameterOptimizer(
            other,
            SPEC,
            dict(weight=2),
            dict(source='fixture'),
            board='fixture',
            initial=2,
            seed_repeats=2,
            resume=history,
        )
        self.assertEqual(resumed.optimizer.runhistory.finished, before)

    def test_common_seed_panels_are_reproducible_and_validation_disjoint(self):
        a = SeedRacer(self.model, seed=42)
        b = SeedRacer(self.model, seed=42)
        self.assertEqual(a.panel, b.panel)
        self.assertEqual(a.validation_panel, b.validation_panel)
        self.assertFalse(set(a.panel) & set(a.validation_panel))
        self.assertTrue(all(s > 2**40 - 1 for s in a.validation_panel))
        self.assertNotIn('seed', self.model.space)

    def test_progressive_cap_and_pending_seeds_prevent_overallocation(self):
        parent = self.initial()
        racer = SeedRacer(self.model, SeedPolicy(interval=8, max_seeds=8))
        self.assertEqual(len(racer.candidates('seed_race')), 1)
        a = self.model.replicate(parent['configuration'], racer.panel[0], 'seed_race')
        self.assertEqual(racer.candidates('seed_race'), [])  # second seed reserved
        self.observe(a)
        self.assertEqual(racer.candidates('validation'), [])  # no exploration epoch yet
        racer = SeedRacer(self.model, SeedPolicy(interval=1, max_seeds=8))
        self.assertTrue(racer.candidates('seed_race'))
        self.assertTrue(racer.candidates('validation'))
        for s in racer.panel[1:3]:
            action = self.model.replicate(parent['configuration'], s, 'seed_race')
            self.observe(action)
        self.assertEqual(len(racer.groups()[0]['seeds']), 4)
        self.assertEqual(racer.candidates('seed_race'), [])

    def test_memory_interruption_does_not_become_bad_parameter_evidence(self):
        parent = self.initial()
        a = self.model.replicate(parent['configuration'], 303, 'seed_race')
        before = self.model.optimizer.runhistory.finished
        self.observe(a, reason='memory-budget')
        self.assertIsNone(self.model.history[-1]['model_status'])
        self.assertEqual(self.model.optimizer.runhistory.finished, before)
        retry = self.model.replicate(parent['configuration'], 303, 'seed_race')
        self.assertEqual(retry.parameters['placement_seed'], a.parameters['placement_seed'])

    def test_near_zero_result_earns_early_four_seed_promotion(self):
        self.initial(opens=1)
        racer = SeedRacer(self.model, SeedPolicy(interval=8))
        self.assertEqual(racer.targets(), (1, False))
        parent = self.model.history[0]
        for seed in racer.panel[:2]:
            action = self.model.replicate(parent['configuration'], seed, 'seed_race')
            self.observe(action, 3)
        self.assertTrue(racer.candidates('seed_race'))  # three measured, fourth allowed

    def test_invalid_policy_rejected(self):
        for kw in [dict(interval=0), dict(max_seeds=1), dict(contenders=0), dict(validation_seeds=17)]:
            with self.assertRaises(ValueError):
                SeedPolicy(**kw)


if __name__ == '__main__':
    unittest.main()
