# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Per-layer minimum outside pad necks (trunk_min): derivation from the power budget (pcbdc.annotations.trunk_minimums),
policy validation, serialisation and the native width rule."""

import json
import math
import os
import tempfile
import unittest
from unittest import mock

from pcbdc.physical import ipc2221_width
from pcbdc.board import DesignError
from pcbdc.annotations import trunk_minimums
from pcbdc.power_audit import trunk_minimum_table
from tests.test_neck_minimum import SOURCE, board, project
from tests.test_power_trunk import RISE
from tests.test_power_trunk import design as audit_design
from tests.support import requires_engine

MM = 1_000_000


def width_mm(amps, external=True):
    """Expected minimum: ipc2221_width rounded up to 0.01 mm (no margin in the fixture environment)."""
    nm = ipc2221_width(amps, RISE, 35e-6 if external else 17.5e-6, external)
    return math.ceil(nm / 10_000 - 1e-9) * 10_000 / MM


def design(loads, trunks=None, preferred_mm=1.0, inner=False):
    d, _ = audit_design(loads, trunks=trunks)
    if inner:  # a 4-layer stack, the net allowed on F.Cu and 0.5 oz In1 (internal)
        d['layers'] = [
            dict(name='F.Cu', copper_thickness_nm=35000),
            dict(name='In1.Cu', copper_thickness_nm=17500),
            dict(name='In2.Cu', copper_thickness_nm=17500),
            dict(name='B.Cu', copper_thickness_nm=35000),
        ]
    d['nets'][0].update(
        width_nm=250_000, preferred_width_nm=round(preferred_mm * MM), allowed_layers=0b11 if inner else 0b1
    )
    return d


def row(rows, net='V'):
    return next(r for r in rows if r['net'] == net)


class Derivation(unittest.TestCase):
    def test_largest_branch_not_the_trunk(self):
        r = row(trunk_minimums(design({'U1': {'a': 0.5}, 'U2': {'a': 0.7}})))
        self.assertEqual((r['branch_a'], r['trunk_a'], r['shared']), (0.7, 1.2, False))
        layer = r['layers']['F.Cu']
        self.assertEqual(layer['applied_mm'], width_mm(0.7))
        self.assertEqual(layer['basis'], 'largest branch')
        self.assertAlmostEqual(layer['trunk_mm'], ipc2221_width(1.2, RISE, 35e-6, True) / MM, places=3)
        self.assertFalse(layer['branch_only'])

    def test_modes_take_the_simultaneous_maximum(self):
        # mode a: 0.9 + 0.1 = 1.0; mode b: 0.2 + 0.6 = 0.8. The trunk is 1.0, the largest branch 0.9.
        r = row(trunk_minimums(design({'U1': {'a': 0.9, 'b': 0.2}, 'U2': {'a': 0.1, 'b': 0.6}})))
        self.assertEqual((r['branch_a'], r['trunk_a']), (0.9, 1.0))

    def test_single_loaded_branch_takes_the_trunk(self):
        r = row(trunk_minimums(design({'U1': {'a': 0.8}, 'U2': {'a': 0.0}})))
        self.assertTrue(r['shared'])
        self.assertEqual(r['layers']['F.Cu']['basis'], 'single branch')
        self.assertEqual(r['layers']['F.Cu']['applied_mm'], width_mm(0.8))

    def test_power_trunk_override_raises_to_the_trunk(self):
        loads = {'U1': {'a': 0.5}, 'U2': {'a': 0.7}}
        r = row(trunk_minimums(design(loads, trunks=[dict(net='V', amps=1.0, reason='t')])))
        self.assertEqual((r['trunk_a'], r['layers']['F.Cu']['basis']), (1.0, 'power_trunk'))
        self.assertEqual(r['layers']['F.Cu']['applied_mm'], width_mm(1.0))
        r = row(trunk_minimums(design(loads, trunks=[dict(net='V', diversity=0.5, reason='t')])))
        self.assertEqual(r['trunk_a'], 0.7)  # 0.6 summed x diversity, never below the largest branch

    def test_impractical_trunk_marks_branch_only(self):
        # 0.5 oz In1 needs about 5x the outer width: the 1.2 A trunk does not fit in the 1.0 mm preferred width there.
        d = design({'U1': {'a': 0.5}, 'U2': {'a': 0.7}}, trunks=[dict(net='V', amps=1.2, reason='t')], inner=True)
        r = row(trunk_minimums(d))
        self.assertFalse(r['layers']['F.Cu']['branch_only'])
        self.assertEqual(r['layers']['F.Cu']['basis'], 'power_trunk')
        inner = r['layers']['In1.Cu']
        self.assertTrue(inner['branch_only'])
        self.assertEqual(inner['basis'], 'largest branch')  # the router keeps the branch width there
        self.assertEqual(inner['applied_mm'], width_mm(0.7, external=False))
        self.assertNotIn('B.Cu', r['layers'])  # only allowed layers
        self.assertTrue(any('In1.Cu' in line and line.endswith('yes') for line in trunk_minimum_table([r])))

    def test_explicit_value_wins_and_zero_removes(self):
        d = design({'U1': {'a': 0.5}, 'U2': {'a': 0.7}})
        r = row(trunk_minimums(d, {'V': {'F.Cu': 0.9}}))
        self.assertEqual((r['layers']['F.Cu']['applied_mm'], r['layers']['F.Cu']['basis']), (0.9, 'explicit'))
        self.assertEqual(r['layers']['F.Cu']['derived_mm'], width_mm(0.7))
        r = row(trunk_minimums(d, {'V': {'F.Cu': 0}}))
        self.assertEqual(r['layers']['F.Cu']['applied_mm'], 0)
        self.assertFalse(r['layers']['F.Cu']['effective'])

    def test_below_the_declared_width_is_not_effective(self):
        r = row(trunk_minimums(design({'U1': {'a': 0.05}, 'U2': {'a': 0.05}})))
        self.assertFalse(r['layers']['F.Cu']['effective'])
        self.assertEqual(trunk_minimum_table([r])[1:], [])


class Policy(unittest.TestCase):
    def test_recorded_and_validated(self):
        b, p = board()
        b.route_net(p, width_mm=0.25, preferred_width_mm=1.0, trunk_min_mm={'F.Cu': 0.7, 'In1.Cu': 0})
        self.assertEqual(b.routing['net_policies']['P']['trunk_min_mm'], {'F.Cu': 0.7, 'In1.Cu': 0.0})
        for bad in ({'In7.Cu': 0.8}, {'In1.Cu': -1}, {'In1.Cu': True}, {'In1.Cu': '0.8'}, {}, [('In1.Cu', 0.8)]):
            b, p = board()
            with self.assertRaises(DesignError, msg=repr(bad)):
                b.route_net(p, width_mm=0.25, trunk_min_mm=bad)
            self.assertNotIn('P', b.routing.get('net_policies', {}))

    def test_serialised_per_layer_and_recorded_in_intent(self):
        from pcbdc.compiler import compile_design

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            (root / 'boards/necks.py').write_text(
                SOURCE.replace("neck_min_mm={'In1.Cu':.6}", "trunk_min_mm={'In1.Cu':.6}")
            )
            with mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}):
                data, _ = compile_design('necks', project=root)
            names = [l['name'] for l in data['layers']]
            nets = {n['name']: n for n in data['nets']}
            self.assertEqual(nets['P']['trunk_min_nm'], [600_000 if l == 'In1.Cu' else 0 for l in names])
            self.assertNotIn('neck_min_nm', nets['P'])
            self.assertNotIn('trunk_min_nm', nets['Q'])  # no budget, no explicit value: format unchanged
            recorded = json.loads(data['intent_json'])['trunk_minimums']['nets']
            self.assertEqual([r['net'] for r in recorded], ['P'])
            self.assertEqual(recorded[0]['layers']['In1.Cu']['basis'], 'explicit')

    def test_direct_policy_edit_is_validated_at_compile(self):
        from pcbdc.compiler import compile_design

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            (root / 'boards/necks.py').write_text(
                SOURCE.replace(
                    ' return b\n', " b.routing['net_policies']['Q']['trunk_min_mm']={'In9.Cu':.6}\n return b\n"
                )
            )
            with (
                mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}),
                self.assertRaisesRegex(ValueError, 'unknown copper layer'),
            ):
                compile_design('necks', project=root)


class Native(unittest.TestCase):
    @requires_engine
    def test_no_track_outside_a_neck_below_the_minimum(self):
        # PadTH pads are wider than 0.6 mm, so no zone is a narrow neck: every P track on In1 keeps the minimum.
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            (root / 'boards/necks.py').write_text(
                SOURCE.replace("neck_min_mm={'In1.Cu':.6}", "trunk_min_mm={'In1.Cu':.6}")
            )
            bundle = root / 'bundle'
            write_bundle('necks', bundle, project=root)
            with Database(bundle) as db, db.candidate() as c:
                c.place(seconds=2)
                c.route(seconds=2, predicates=1_000_000)
                index = {n['name']: i for i, n in enumerate(db.design['nets'])}
                layer = [l['name'] for l in db.design['layers']].index('In1.Cu')
                tracks = [m for m in c.copper() if not m.drill_nm and m.layers == 1 << layer]
                p = [m.width_nm for m in tracks if m.net == index['P']]
                q = [m.width_nm for m in tracks if m.net == index['Q']]
                self.assertTrue(p and q, 'both nets route on In1 only')
                self.assertGreaterEqual(min(p), 600_000)
                self.assertEqual(min(q), 250_000)


if __name__ == '__main__':
    unittest.main()
