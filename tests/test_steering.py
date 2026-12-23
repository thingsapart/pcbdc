# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Matched controls, bundle credit, bounded memory and actual proposal provenance."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcbdc.search.parameters import DAY, GuidedOptimizer, ParameterOptimizer, RuleWeights
from tests.support import requires_smac

SPEC = dict(
    version=1,
    parameters={
        'fanout': dict(type='ordinal', choices=[1, 1.5, 2], default=1),
        'inflation': dict(type='ordinal', choices=[50, 100, 150], default=100),
    },
)
BASE = dict(fanout=1, inflation=100)
RULES = [
    dict(id='escape', parameter='fanout', direction=1, metric='blocked', threshold=0),
    dict(id='crowding', parameter='inflation', direction=1, metric='density', threshold=1),
]


@requires_smac
class SteeringContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.model = ParameterOptimizer(
            self.root, SPEC, BASE, dict(source='test'), board='fixture', initial=2, seed_repeats=2
        )
        self.weights = RuleWeights(self.root / 'weights.json', dict(board='fixture'))
        self.guided = GuidedOptimizer(self.model, SPEC, RULES, self.weights, seed=0)

    def tearDown(self):
        self.tmp.cleanup()

    def observe(self, opens, reason=None):
        self.guided.observe(
            dict(
                reason=reason,
                wall_s=1,
                metrics={'blocked': dict(value=4, support=4), 'density': dict(value=2, support=4)},
            ),
            dict(eligible=True, complete=False, opens=opens, score=[0, opens, opens]) if opens is not None else None,
        )

    def parent(self):
        self.model.external(BASE, 7, dict(kind='control'))
        self.observe(5)

    def test_single_same_seed_credit_and_model_ingestion(self):
        self.parent()
        with (
            patch.object(self.guided.rng, 'random', return_value=0.9),
            patch.object(self.guided.rng, 'randint', return_value=1),
        ):
            action = self.guided([], None, set(), None, 0)
        event = self.model.pending['proposal']
        self.assertEqual(event['configuration_origin'], 'heuristic')
        self.assertEqual(event['decision']['kind'], 'single')
        self.assertEqual(self.model.pending['seed'], 7)
        self.assertEqual(action.kind, 'fresh')
        self.assertIsNone(action.parent)
        self.observe(3)
        self.assertEqual(len(self.weights.events), 1)
        self.assertEqual(self.weights.events[0]['after'], 1.5)
        self.assertEqual(self.model.optimizer.runhistory.finished, 2)
        recorded = json.loads((self.root / 'optimizer-history.json').read_text())
        self.assertEqual(recorded['observations'][-1]['score'], [0, 3, 3])

    def test_bundle_only_credit_then_conditional_ablation(self):
        self.parent()
        with (
            patch.object(self.guided.rng, 'random', side_effect=[0.9] + [0.1] * 100),
            patch.object(self.guided.rng, 'randint', return_value=2),
        ):
            self.guided([], None, set(), None, 0)
        self.assertEqual(self.model.pending['proposal']['decision']['kind'], 'bundle')
        self.observe(2)
        self.assertIn('bundle', self.weights.events[0]['rule'])
        self.assertEqual(len(self.guided.queue), 2)
        self.guided([], None, set(), None, 1)
        self.assertEqual(self.model.pending['proposal']['decision']['kind'], 'ablation')
        self.observe(4)
        self.assertEqual(self.weights.events[-1]['factor'], 1.5)

    def test_cancel_censors_rule_and_model_and_missing_metrics_do_not_trigger(self):
        self.parent()
        parent = self.model.history[0]
        parent['metrics'] = {}
        self.assertEqual(self.guided.candidates(parent), [])
        self.guided.dispatch(
            dict(fanout=1.5, inflation=100),
            7,
            dict(kind='single', control_id=parent['id'], changes=[dict(rule=dict(id='escape'))]),
        )
        self.observe(None, 'interrupted')
        self.assertIsNone(self.model.history[-1]['model_status'])
        self.assertEqual(self.weights.events, [])

    def test_decay_expiry_cap_and_context_isolation(self):
        now = [100 * DAY]
        a = RuleWeights(self.root / 'decay.json', 'a', clock=lambda: now[0])
        b = RuleWeights(a.path, 'b', clock=lambda: now[0])
        a.update('fanout', 0.5, {})
        self.assertEqual(b.get('fanout'), 1)
        now[0] += 14 * DAY
        self.assertAlmostEqual(a.get('fanout'), 0.5**0.5)
        now[0] += 91 * DAY
        self.assertEqual(a.get('fanout'), 1)
        for i in range(260):
            a.update(str(i), 0.5, {})
        self.assertLessEqual(len(json.loads(a.path.read_text())['entries']), 256)
