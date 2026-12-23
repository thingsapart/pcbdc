# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared power blueprints remain usable after explicit package pin migrations."""

import unittest

from pcbdc.intent import remap_frozen_pins


class FrozenPinMapContract(unittest.TestCase):
    def test_simultaneous_endpoints_branch_ids_and_structured_pins(self):
        source = {
            'nodes': [
                {'id': 'U1.1', 'pin': {'ref': 'U1', 'pin': '1'}},
                {'id': 'U1.2', 'pin': {'ref': 'U1', 'pin': '2'}},
            ],
            'branches': [{'id': 'U1.1=>U1.2', 'from': 'U1.1', 'to': 'U1.2'}],
            'other': ['U1.10', 'XU1.1', 'U1.1long'],
        }
        mapped = remap_frozen_pins(source, {'U1.1': 'U1.2', 'U1.2': 'U1.1'})
        self.assertEqual(mapped['nodes'][0], {'id': 'U1.2', 'pin': {'ref': 'U1', 'pin': '2'}})
        self.assertEqual(mapped['branches'][0], {'id': 'U1.2=>U1.1', 'from': 'U1.2', 'to': 'U1.1'})
        self.assertEqual(mapped['other'], source['other'])
        self.assertEqual(source['nodes'][0]['id'], 'U1.1')


if __name__ == '__main__':
    unittest.main()
