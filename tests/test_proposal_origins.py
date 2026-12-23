# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import tempfile
import unittest
from pathlib import Path

from pcbdc.search.parameters import ParameterOptimizer, proposal_origin
from tests.support import requires_smac


class ProposalOriginContracts(unittest.TestCase):
    def test_ranked_random_pool_is_model_guidance_not_random_exploration(self):
        self.assertEqual(proposal_origin('Acquisition Function Maximizer: Random Search (sorted)'), 'model_acquisition')
        self.assertEqual(proposal_origin('Acquisition Function Maximizer: Local Search'), 'model_acquisition')
        self.assertEqual(proposal_origin('Random Search'), 'random_exploration')
        self.assertEqual(proposal_origin('Random Search (max retries, no candidates)'), 'random_exploration')
        self.assertEqual(proposal_origin('Initial design'), 'initial_design')
        self.assertEqual(proposal_origin('New future plugin'), 'unknown')
        self.assertEqual(proposal_origin(None), 'unknown')

    @requires_smac
    def test_real_origins_repeat_attribution_and_unfinished_proposal_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            optimizer = ParameterOptimizer(
                Path(tmp),
                dict(version=1, parameters={'x': dict(type='float', bounds=[0, 1], default=0.5)}),
                dict(x=0.5),
                dict(source='fixture'),
                board='fixture',
                initial=2,
                seed_repeats=2,
            )
            for i in range(20):
                action = optimizer([], None, set(), None, i)
                saved = json.loads(optimizer.path.read_text())
                event = saved['proposals'][-1]
                self.assertTrue(event['configuration_origin_raw'])
                self.assertEqual(event['configuration_origin'], proposal_origin(event['configuration_origin_raw']))
                self.assertEqual(saved['pending']['proposal']['id'], event['id'])
                opens = round(10 * action.parameters['settings']['x']) + 1
                entry = dict(wall_s=1, reason=None)
                optimizer.observe(entry, dict(eligible=True, complete=False, opens=opens, score=[0, opens, opens]))
                self.assertEqual(entry['proposal']['id'], event['id'])
            saved = json.loads(optimizer.path.read_text())
            self.assertIsNone(saved['pending'])
            origins = optimizer.summary()['evaluated_new_configuration_origins']
            self.assertGreater(origins.get('model_acquisition', 0), 0)
            self.assertGreater(origins.get('random_exploration', 0), 0)
            self.assertEqual(origins.get('unknown', 0), 0)
            originals = {e['id']: e for e in saved['proposals']}
            repeats = [r['proposal'] for r in saved['observations'] if r['proposal']['allocation'] == 'seed_repeat']
            self.assertTrue(repeats)
            for event in repeats:
                first = originals[event['original_proposal_id']]
                self.assertEqual(event['configuration_origin_raw'], first['configuration_origin_raw'])
            optimizer([], None, set(), None, 20)
            self.assertEqual(json.loads(optimizer.path.read_text())['pending']['proposal']['status'], 'proposed')


if __name__ == '__main__':
    unittest.main()
