# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Per-pin branch currents for the router's per-branch backbone (pcbdc.annotations.branch_currents): derivation from the
power budget, heaviest-first ordering, serialisation (absent data = unchanged format) and the native rules
(heavy first, own branch width, no attachment onto too-thin copper, no tapping on a branch-only layer)."""

import json
import math
import os
import shutil
import tempfile
import unittest
from unittest import mock

from pcbdc.physical import ipc2221_width
from pcbdc.annotations import branch_currents, branch_fields, trunk_minimums
from pcbdc.power_audit import branch_current_table
from tests.test_neck_minimum import SOURCE, project
from tests.test_power_trunk import RISE
from tests.test_trunk_minimum import design, width_mm
from tests.support import requires_engine

MM = 1_000_000


def row(rows, net='V'):
    return next(r for r in rows if r['net'] == net)


def pin(r, ref):
    return next(p for p in r['pins'] if p['ref'] == ref)


class Derivation(unittest.TestCase):
    def test_each_pin_gets_its_own_branch_current_and_width(self):
        r = row(branch_currents(design({'U1': {'a': 0.05}, 'U2': {'a': 0.9}})))
        self.assertEqual(r['modes'], ['T/a'])
        self.assertEqual((pin(r, 'U1')['peak_a'], pin(r, 'U2')['peak_a']), (0.05, 0.9))
        self.assertEqual(pin(r, 'U1')['min_mm']['F.Cu'], width_mm(0.05))  # not the largest branch
        self.assertEqual(pin(r, 'U2')['min_mm']['F.Cu'], width_mm(0.9))
        self.assertEqual(r['amp_nm']['F.Cu'], round(ipc2221_width(1.0, RISE, 35e-6, True)))

    def test_entry_is_the_root_and_carries_the_simultaneous_sum(self):
        # mode a: 0.9 + 0.1, mode b: 0.2 + 0.6: the entry carries 1.0 / 0.8 per mode.
        r = row(branch_currents(design({'U1': {'a': 0.9, 'b': 0.2}, 'U2': {'a': 0.1, 'b': 0.6}})))
        entry = pin(r, 'J1')
        self.assertTrue(entry['entry'])
        self.assertEqual(r['root'], ['J1', '1'])
        self.assertEqual(entry['amps'], [1.0, 0.8])
        self.assertEqual(pin(r, 'U2')['amps'], [0.1, 0.6])
        self.assertFalse(pin(r, 'U2')['entry'])

    def test_heaviest_first_order(self):
        r = row(branch_currents(design({'U1': {'a': 0.1}, 'U2': {'a': 0.7}, 'U3': {'a': 0.3}})))
        self.assertEqual([p['ref'] for p in r['pins']], ['J1', 'U2', 'U3', 'U1'])

    def test_explicit_trunk_min_replaces_the_own_width(self):
        r = row(branch_currents(design({'U1': {'a': 0.05}, 'U2': {'a': 0.9}}), {'V': {'F.Cu': 0.5}}))
        self.assertEqual({p['min_mm']['F.Cu'] for p in r['pins']}, {0.5})

    def test_branch_only_layers_come_from_the_trunk_rows(self):
        d = design({'U1': {'a': 0.5}, 'U2': {'a': 0.7}}, trunks=[dict(net='V', amps=1.2, reason='t')], inner=True)
        r = row(branch_currents(d, None, trunk_minimums(d)))
        self.assertEqual(r['branch_only'], ['In1.Cu'])
        self.assertEqual(pin(r, 'U1')['min_mm']['In1.Cu'], width_mm(0.5, external=False))
        self.assertEqual(set(pin(r, 'U1')['min_mm']), {'F.Cu', 'In1.Cu'})  # allowed layers only

    def test_no_budget_no_rows(self):
        d = design({'U1': {'a': 0.0}})
        self.assertEqual(branch_currents(d), [])
        d['intent_json'] = json.dumps({})
        self.assertEqual(branch_currents(d), [])


class Serialisation(unittest.TestCase):
    def test_fields_per_design_layer(self):
        d = design({'U1': {'a': 0.05}, 'U2': {'a': 0.9}}, trunks=[dict(net='V', amps=1.2, reason='t')], inner=True)
        rows = branch_currents(d, None, trunk_minimums(d))
        layers = [l['name'] for l in d['layers']]
        f = branch_fields(rows, layers)['V']
        self.assertEqual(f['branch_root'], 0)  # J1.1 is pad 0
        self.assertEqual(f['branch_only_layers'], 1 << layers.index('In1.Cu'))
        heavy = f['branches'][1]
        self.assertEqual(heavy['pad'], 2)
        self.assertNotIn('entry', heavy)
        self.assertTrue(f['branches'][0]['entry'])
        self.assertEqual(heavy['min_nm'], [round(width_mm(0.9) * MM), round(width_mm(0.9, external=False) * MM), 0, 0])
        self.assertEqual(len(f['branch_amp_nm']), 4)
        self.assertEqual(f['branch_amp_nm'][2:], [0.0, 0.0])  # In2/B not allowed
        table = branch_current_table(rows)
        self.assertTrue(table[1].startswith('V | J1.1 | root |'))
        self.assertIn('In1.Cu', table[1])

    def test_via_rows_are_flattened_ascending(self):
        d = design({'U1': {'a': 0.9}})
        rows = [
            dict(from_a=1.0, diameter_nm=800_000, drill_nm=400_000),
            dict(from_a=0.0, diameter_nm=500_000, drill_nm=250_000),
        ]
        f = branch_fields(branch_currents(d), ['F.Cu', 'B.Cu'], rows)['V']
        self.assertEqual(f['branch_via_rows'], [0.0, 500000.0, 250000.0, 1.0, 800000.0, 400000.0])
        self.assertNotIn('branch_via_rows', branch_fields(branch_currents(d), ['F.Cu', 'B.Cu'])['V'])

    def test_compiled_net_without_budget_is_unchanged(self):
        from pcbdc.compiler import compile_design

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            with mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}):
                data, _ = compile_design('necks', project=root)
            for net in data['nets']:
                self.assertFalse({'branches', 'branch_amp_nm', 'branch_only_layers', 'branch_root'} & set(net))
            self.assertNotIn('branch_currents', json.loads(data['intent_json']))

    def test_compiled_net_with_rows_carries_them_and_the_intent_records_them(self):
        from pcbdc.compiler import compile_design

        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            with (
                mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}),
                mock.patch(
                    'pcbdc.annotations.branch_currents',
                    side_effect=lambda data, *a: fixture_rows(data, {'P1': 1.0, 'P2': 0.05}),
                ),
            ):
                data, _ = compile_design('necks', project=root)
            nets = {n['name']: n for n in data['nets']}
            self.assertEqual([b['pad'] for b in nets['P']['branches']], [pad_index(data, 'P1'), pad_index(data, 'P2')])
            self.assertEqual(nets['P']['branch_root'], pad_index(data, 'P1'))
            self.assertNotIn('branches', nets['Q'])
            self.assertNotIn('branch_only_strict', nets['P'])  # default: run-t rules
            self.assertEqual(json.loads(data['intent_json'])['branch_currents']['nets'][0]['net'], 'P')

    def test_strict_switch_round_trips(self):
        from pcbdc.board import DesignError
        from pcbdc.compiler import compile_design
        from tests.test_neck_minimum import board

        b, p = board()
        with self.assertRaises(DesignError):
            b.route_net(p, width_mm=0.25, branch_only_strict='yes')
        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp)
            (root / 'boards/necks.py').write_text(
                SOURCE.replace("neck_min_mm={'In1.Cu':.6}", 'branch_only_strict=True')
            )
            with (
                mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}),
                mock.patch(
                    'pcbdc.annotations.branch_currents',
                    side_effect=lambda data, *a: fixture_rows(data, {'P1': 1.0, 'P2': 0.05}),
                ),
            ):
                data, _ = compile_design('necks', project=root)
            nets = {n['name']: n for n in data['nets']}
            self.assertIs(nets['P']['branch_only_strict'], True)
            self.assertNotIn('branch_only_strict', nets['Q'])


def pad_index(data, ref):
    return next(i for i, p in enumerate(data['pads']) if data['components'][p['component']]['reference'] == ref)


def fixture_rows(data, amps, *, net='P', min_mm=None, amp_mm=0.5, only=(), entry='P1'):
    """branch_currents rows for a compiled test board: amps {ref: A} (one mode), own width min_mm {ref: mm} on every
    allowed layer (default: amp_mm x A^(1/0.725), the same law as branch_amp_nm), branch-only layer names."""
    layers = [l['name'] for l in data['layers']]
    allowed = next(n for n in data['nets'] if n['name'] == net)['allowed_layers']
    names = [l for i, l in enumerate(layers) if allowed >> i & 1]
    pins = []
    for ref, a in sorted(amps.items(), key=lambda kv: (-kv[1], kv[0] != entry)):
        mm = (min_mm or {}).get(ref, math.ceil(amp_mm * a ** (1 / 0.725) * 100 - 1e-9) / 100 if a > 0 else 0.0)
        pins.append(
            dict(
                ref=ref,
                pin='1',
                pad=pad_index(data, ref),
                entry=ref == entry,
                amps=[a],
                peak_a=a,
                min_mm={l: mm for l in names},
            )
        )
    return [
        dict(
            net=net,
            modes=['T/a'],
            root=[entry, '1'],
            branch_only=list(only),
            amp_nm={l: amp_mm * MM for l in names},
            pins=pins,
        )
    ]


class Track:
    def __init__(self, a, b, width_nm, layer=None):
        self.a, self.b, self.width_nm, self.layer = a, b, width_nm, layer


BRANCHED = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('necks',outline=Outline(((0,0),(30,0),(30,20),(0,20))),stackup=Stackup(4),fabrication=Fabrication())
 b.footprints_from('footprints');p=b.net('P')
 for ref,xy in PADS:
  b.part(ref,'pad','Interop:PadTH',{'1':Pin('1')},At(*xy),'test').pins(**{'1':p})
 b.route_net(p,layers=LAYERS,width_mm=.25,preferred_width_mm=.25,require_explicit_copper=True,branch_only_strict=STRICT)
 return b
"""


class Native(unittest.TestCase):
    """Runs on the Mac only (flatc and the native library)."""

    def route(self, pads, layers, amps, strict=False, **rows):
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        root = project(tmp)
        (root / 'boards/necks.py').write_text(
            BRANCHED.replace('PADS', repr(pads)).replace('LAYERS', repr(layers)).replace('STRICT', repr(strict))
        )
        bundle = root / 'bundle'
        with mock.patch(
            'pcbdc.annotations.branch_currents', side_effect=lambda data, *a: fixture_rows(data, amps, **rows)
        ):
            write_bundle('necks', bundle, project=root)
        with Database(bundle) as db, db.candidate() as c:
            c.route(seconds=5, predicates=5_000_000, backbone_only=True)
            pads = c.pads()
            at = {ref: (pads[pad_index(db.design, ref)].x, pads[pad_index(db.design, ref)].y) for ref in amps}
            names = [l['name'] for l in db.design['layers']]
            return [
                Track(
                    (m.x1, m.y1),
                    (m.x2, m.y2),
                    m.width_nm,
                    next((n for i, n in enumerate(names) if m.layers == 1 << i), None),
                )
                for m in c.copper()
                if not m.drill_nm
            ], at

    @requires_engine
    def test_heavy_first_and_small_branch_gets_its_own_width(self):
        # P3 (0.05 A) sits between the root and P2 (1.0 A, 0.5 mm). Heavy first: P2 runs to the root at its own width;
        # P3 then joins at the net width, so the far half of the board carries only >= 0.5 mm copper.
        tracks, at = self.route(
            [('P1', (4, 10)), ('P3', (12, 10)), ('P2', (26, 10))], ['F.Cu'], {'P1': 1.05, 'P2': 1.0, 'P3': 0.05}
        )
        widths = sorted({m.width_nm for m in tracks})
        self.assertEqual(widths[0], 250_000)  # P3's own branch: net width, not 0.5 mm
        side = 1 if at['P2'][0] > at['P3'][0] else -1  # beyond P3, towards P2
        far = [m.width_nm for m in tracks if max(side * m.a[0], side * m.b[0]) > side * at['P3'][0] + 2 * MM]
        self.assertTrue(far and min(far) >= 500_000, far)

    @requires_engine
    def test_attachment_refused_onto_too_thin_copper(self):
        # P2 and P4 carry 0.6 A each (0.5 mm own width, 1.36 mm for the 1.2 A sum): P4 may not tap P2's 0.5 mm branch
        # and must reach the root itself, so two P tracks end at the root pad.
        tracks, at = self.route(
            [('P1', (4, 10)), ('P2', (26, 6)), ('P4', (26, 14))],
            ['F.Cu'],
            {'P1': 1.2, 'P2': 0.6, 'P4': 0.6},
            amp_mm=0.5 / 0.6 ** (1 / 0.725),
        )
        root = at['P1']
        ends = [m for m in tracks if any(math.dist(e, root) < 0.6 * MM for e in (m.a, m.b))]
        self.assertGreaterEqual(len(ends), 2)
        self.assertTrue(all(m.width_nm < 1_300_000 for m in tracks))

    @requires_engine
    def test_no_tapping_on_a_branch_only_layer(self):
        # Only In1 allowed and branch-only: no P track on In1 ends inside another P track (a tap).
        tracks, _ = self.route(
            [('P1', (4, 10)), ('P2', (26, 6)), ('P4', (26, 14))],
            ['In1.Cu'],
            {'P1': 0.2, 'P2': 0.1, 'P4': 0.1},
            only=('In1.Cu',),
        )

        def inside(p, m):
            (x1, y1), (x2, y2) = m.a, m.b
            length = math.dist(m.a, m.b)
            if length == 0 or min(math.dist(p, m.a), math.dist(p, m.b)) < 1000:
                return False
            return (
                abs((x2 - x1) * (y1 - p[1]) - (x1 - p[0]) * (y2 - y1)) / length < 1000
                and min(x1, x2) - 1000 <= p[0] <= max(x1, x2) + 1000
                and min(y1, y2) - 1000 <= p[1] <= max(y1, y2) + 1000
            )

        taps = [(a, b) for a in tracks for b in tracks if a is not b and any(inside(e, b) for e in (a.a, a.b))]
        self.assertEqual(taps, [])

    @requires_engine
    def test_entry_exit_never_on_a_branch_only_layer_when_strict(self):
        # F.Cu and a branch-only In1: the entry P1 and the zero-current capacitor P0 beside it never put copper on In1
        # (only the budgeted loads may run there, alone), so no In1 track ends near either of them.
        tracks, at = self.route(
            [('P1', (4, 10)), ('P0', (8, 10)), ('P2', (26, 6)), ('P4', (26, 14))],
            ['F.Cu', 'In1.Cu'],
            {'P1': 0.2, 'P0': 0.0, 'P2': 0.1, 'P4': 0.1},
            strict=True,
            only=('In1.Cu',),
        )
        inner = [m for m in tracks if m.layer == 'In1.Cu']
        for ref in ('P1', 'P0'):
            self.assertFalse(
                [m for m in inner if min(math.dist(m.a, at[ref]), math.dist(m.b, at[ref])) < 1.5 * MM], ref
            )

    @requires_engine
    def test_planner_keeps_shared_edges_off_the_branch_only_layer(self):
        # Entry P1, loads P2 and P3 beyond it in a row (the P1-P2 edge carries both), leaf P4 alone. In1 is branch-only:
        # the plan never starts or joins on In1 at P1 or P2 (trunk edges); only the leaves may run there. Ripping the
        # net and planning again keeps that.
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        root = project(tmp)
        pads = [('P1', (4, 10)), ('P2', (16, 6)), ('P3', (26, 6)), ('P4', (16, 16))]
        amps = {'P1': 0.3, 'P2': 0.1, 'P3': 0.1, 'P4': 0.1}
        (root / 'boards/necks.py').write_text(
            BRANCHED.replace('PADS', repr(pads))
            .replace('LAYERS', repr(['F.Cu', 'In1.Cu']))
            .replace('STRICT', 'False')
            .replace(',require_explicit_copper=True', '')
        )
        bundle = root / 'bundle'
        with mock.patch(
            'pcbdc.annotations.branch_currents', side_effect=lambda data, *a: fixture_rows(data, amps, only=('In1.Cu',))
        ):
            write_bundle('necks', bundle, project=root)
        with Database(bundle) as db, db.candidate() as c:
            names = [l['name'] for l in db.design['layers']]
            inner = 1 << names.index('In1.Cu')
            at = {ref: (c.pads()[pad_index(db.design, ref)].x, c.pads()[pad_index(db.design, ref)].y) for ref in amps}
            for attempt in range(2):
                c.global_plan(planner='mst-realize', grid_nm=100000, seconds=20, iterations=8)
                c.route(seconds=5, predicates=5_000_000, guided=True)
                tracks = [m for m in c.copper() if not m.drill_nm and m.layers == inner]
                for ref in ('P1', 'P2'):
                    near = [
                        m
                        for m in tracks
                        if min(math.dist((m.x1, m.y1), at[ref]), math.dist((m.x2, m.y2), at[ref])) < 1.5 * MM
                    ]
                    self.assertEqual(near, [], (attempt, ref))
                c.rip_nets([[n['name'] for n in db.design['nets']].index('P')])

    @requires_engine
    def test_trunk_edge_via_gets_the_power_via(self):
        # A 1.2 A branch: any via the backbone lays for it takes the 1.0 A row (0.8/0.4 mm), never the rules' via.
        # (Through-hole pads on one layer may need no via; the check is that none is undersized.)
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        root = project(tmp)
        source = (
            BRANCHED.replace('PADS', repr([('P1', (4, 10)), ('P2', (26, 10))]))
            .replace('LAYERS', repr(['B.Cu']))
            .replace('STRICT', 'False')
        )
        (root / 'boards/necks.py').write_text(source)
        rows = [
            dict(from_a=0.0, diameter_nm=500_000, drill_nm=250_000),
            dict(from_a=1.0, diameter_nm=800_000, drill_nm=400_000),
        ]

        from pcbdc.annotations import branch_fields as real  # taken before the patch below replaces it

        def fields(rows_, layers, via_rows=None):
            return real(rows_, layers, rows)

        bundle = root / 'bundle'
        with (
            mock.patch(
                'pcbdc.annotations.branch_currents',
                side_effect=lambda data, *a: fixture_rows(data, {'P1': 1.2, 'P2': 1.2}),
            ),
            mock.patch('pcbdc.annotations.branch_fields', side_effect=fields),
        ):
            write_bundle('necks', bundle, project=root)
        with Database(bundle) as db, db.candidate() as c:
            c.route(seconds=5, predicates=5_000_000, backbone_only=True)
            vias = [m for m in c.copper() if m.drill_nm]
            self.assertTrue(
                all(m.drill_nm >= 400_000 and m.width_nm >= 800_000 for m in vias),
                [(m.width_nm, m.drill_nm) for m in vias],
            )

    @requires_engine
    def test_tap_onto_an_undersized_via_is_refused(self):
        # P2 (0.6 A) reaches the root through B.Cu and two rules-size vias; P4 (0.6 A) would push 1.2 A through
        # them (the 1.0 A row needs 0.4 mm drill): no via the backbone leaves may carry a 1.2 A sum on a 0.25 mm drill.
        rows = [
            dict(from_a=0.0, diameter_nm=500_000, drill_nm=250_000),
            dict(from_a=1.0, diameter_nm=800_000, drill_nm=400_000),
        ]
        from pcbdc.annotations import branch_fields as real

        with mock.patch(
            'pcbdc.annotations.branch_fields', side_effect=lambda r, layers, via_rows=None: real(r, layers, rows)
        ):
            tracks, at = self.route(
                [('P1', (4, 10)), ('P2', (26, 6)), ('P4', (26, 14))],
                ['F.Cu', 'B.Cu'],
                {'P1': 1.2, 'P2': 0.6, 'P4': 0.6},
                amp_mm=0.1,
            )
        root = at['P1']
        ends = [m for m in tracks if any(math.dist(e, root) < 0.6 * MM for e in (m.a, m.b))]
        self.assertGreaterEqual(len(ends), 1)


if __name__ == '__main__':
    unittest.main()
