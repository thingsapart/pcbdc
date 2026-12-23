# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Lean end-to-end contracts, deliberately not implementation-mirroring tests."""

import ctypes as C
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT)]
from unittest.mock import patch

from pcbdc.check import (
    assess_global,
    campaign_gates,
    check_kicad,
    compare_connectivity,
    export_kicad,
    plane_feedback,
    preserve_connectivity,
    ranking_report,
)
from pcbdc.compiler import write_bundle
from pcbdc.project import canonical
from pcbdc.engine import Cancellation, Database, NativeError, Pose, RouteOptions, UnsupportedError, checked
from pcbdc.views import render
from tests.support import requires


@requires('flatc', 'native', 'kicad')
class NativeContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {'PCBDC_PROJECT': str(ROOT / 'tests/project')})
        cls.environment.start()
        cls.temporary = tempfile.TemporaryDirectory(prefix='pcbdc-contract-')
        cls.output = Path(cls.temporary.name)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()
        cls.environment.stop()

    def test_coordinated_bundle_allocation_and_replay(self):
        output = self.output / 'bundles-coordinated'
        write_bundle('bundle_fixture', output)
        for pitch in (100000, 200000):
            with self.subTest(pitch=pitch), Database(output) as db, db.candidate() as candidate:
                options = dict(
                    planner='coordinated',
                    grid_nm=pitch,
                    seconds=5,
                    iterations=4,
                    seed=1,
                    cache_directory=output / str(pitch),
                )
                plan = candidate.global_plan(**options)
                guides = candidate.global_guides()
                allocation = guides['coordination']
                self.assertEqual(plan['termination'], 'allocation-converged')
                self.assertEqual(plan['unplanned_connections'], 0)
                self.assertGreater(allocation['iterations'][0]['conflicting_task_pairs'], 0)
                self.assertEqual(allocation['iterations'][-1]['conflicting_task_pairs'], 0)
                self.assertTrue(allocation['iterations'][0]['spatial_history'])
                self.assertEqual(sum(t['bundle'] for t in allocation['tasks']), 2)
                self.assertFalse(plan['heuristic_ranking_enabled'])
                self.assertFalse(candidate.copper())
                result = candidate.route(
                    seconds=5, expansions=1000000, predicates=20000000, grid_nm=pitch, seed=1, guided=True, fresh=True
                )
                self.assertEqual(result['unresolved_pads'], 0)
                self.assertEqual(result['detailed']['allocated_branches_realized'], 7)
                self.assertEqual(result['detailed']['allocated_branches_failed'], 0)
                self.assertEqual(result['maze_searches'], 0)
                state = output / f'allocated-{pitch}.pcst'
                candidate.save(state)
                count = len(candidate.copper())
                with Database(output) as restarted, restarted.candidate(state) as restored:
                    replay = restored.global_plan(**options)
                    self.assertEqual(replay['cache'], 'persisted')
                    self.assertEqual(restored.global_guides()['guides'], guides['guides'])
                    repeated = restored.route(
                        seconds=5, expansions=1000000, predicates=20000000, grid_nm=pitch, seed=1, guided=True
                    )
                    self.assertEqual(repeated['detailed']['allocated_branches_reused'], 7)
                    self.assertEqual(len(restored.copper()), count)
                    self.assertEqual(repeated['unresolved_pads'], 0)
                    incremental = restored.global_plan(**dict(options, planner='coordinated-repair'))
                    self.assertEqual(incremental['required_branches'], 0)
                    self.assertTrue(incremental['retained_native_seed'])
                    with self.assertRaisesRegex(NativeError, 'retained copper seed'):
                        restored.route(seconds=1, guided=True, fresh=True)
                    continued = restored.route(seconds=1, grid_nm=pitch, seed=1, guided=True)
                    self.assertEqual(continued['reuse_reason'], 'coordinated-plan-retained-copper')
                    self.assertEqual(continued['unresolved_pads'], 0)
                    self.assertEqual(len(restored.copper()), count)
                board = output / f'allocated-{pitch}.kicad_pcb'
                export_kicad(candidate, board)
                checked = check_kicad(board)
                self.assertEqual(checked['missing_connection_records'], 0)
                self.assertEqual(checked['physical_errors'], 0)
                self.assertEqual(checked['independent_rule_findings'], [])

    def test_typed_intent_precedence_and_defaults(self):
        # Authored > frozen > default, one role per family, connectors never owned,
        # and the typed tables survive flatc and native open (ABI round trip).
        output = self.output / 'intent'
        write_bundle('intent_fixture', output)
        report = json.loads((output / 'intent-report.json').read_text())
        with Database(output) as db:
            design = db.design
            refs = [c['reference'] for c in design['components']]
            found = {
                (r['kind'], refs[r['a']['component']], refs[r['b']['component']]): r['provenance'].split(':')[0]
                for r in design['relationships']
            }
            self.assertEqual(
                found,
                {
                    ('bulk', 'C2', 'U1'): 'authored',
                    ('decouples', 'C1', 'U1'): 'default',
                    ('protects', 'D1', 'J9'): 'default',
                    ('support', 'R1', 'U1'): 'default',
                },
            )
            self.assertEqual(
                {refs[o['member']]: refs[o['owner']] for o in design['ownership']}, dict(C3='U1', D1='U1', R1='U1')
            )
            self.assertIn(('owner/U1', 'circuit'), [(g['name'], g['kind']) for g in design['placement_groups']])
        self.assertEqual(sum(report['parts']['by_class'].values()), len(refs))

    def test_routing_mutation_invalidates_copper(self):
        output = self.output / 'routing-mutation'
        write_bundle('routing_mutation_fixture', output)
        with Database(output) as db, db.candidate() as parent:
            options = dict(seconds=2, expansions=100000, seed=1)
            self.assertEqual(parent.route(**options)['unresolved_pads'], 0)
            planning = dict(planner='coordinated', grid_nm=200000, seconds=5, iterations=4, seed=1)
            original_plan = parent.global_plan(**planning)
            index = next(i for i, component in enumerate(db.design['components']) if component['reference'] == 'J4')
            with parent.fork() as child, db.candidate() as fresh:
                pose = child.poses()[index]
                pose.x += 1_000_000
                child.set_pose(index, pose)
                fresh.set_pose(index, pose)
                self.assertEqual(child.report()['routing']['status'], 'stale-after-placement-change')
                with self.assertRaisesRegex(NativeError, 'stale'):
                    child.copper()
                with self.assertRaisesRegex(NativeError, 'Reevaluate'):
                    child.save(output / 'stale.pcst')
                actual = child.route(**options)
                expected = fresh.route(**options)
                self.assertGreater(actual['inherited_copper'], 0)
                self.assertGreater(actual['invalidated_copper'], 0)
                self.assertEqual(actual['reuse_reason'], 'local-region-and-net-invalidation')
                self.assertEqual(actual['dirty_regions'], 1)
                self.assertEqual(actual['unresolved_pads'], expected['unresolved_pads'])
                self.assertEqual([c.dictionary() for c in child.copper()], [c.dictionary() for c in fresh.copper()])
                self.assertEqual(actual['unresolved_pads'], 0)
                board = output / 'mutated.kicad_pcb'
                export_kicad(child, board)
                checked = check_kicad(board)
                self.assertEqual(checked['missing_connection_records'], 0)
                self.assertEqual(checked['physical_errors'], 0)
                changed = child.global_plan(**planning)
                rebuilt = fresh.global_plan(**planning)
                self.assertNotEqual(changed['resource_key'], original_plan['resource_key'])
                self.assertEqual(changed['channel_cache'], 'rebuilt')
                self.assertEqual(changed['resource_key'], rebuilt['resource_key'])
                self.assertEqual(child.global_guides()['guides'], fresh.global_guides()['guides'])
            changed_policy = parent.route(**dict(options, seed=2))
            self.assertEqual(changed_policy['inherited_copper'], 0)
            self.assertEqual(changed_policy['reuse_reason'], 'routing-policy-changed')

    def test_pair_length_match_trombones_the_shorter_net(self):
        # Polish 1c (PCBDC_PAIR_MATCH_NM): N runs 1.66 mm longer than P; P gets bumps away from N until the
        # skew is within the target, and both nets stay whole.
        from pcbdc import engine

        output = self.output / 'pair-match'
        write_bundle('pair_fixture', output)
        mm = lambda v: round(v * 1e6)

        def track(net, points):
            return [
                f'{net}|F.Cu|200000|{mm(a[0])}|{mm(a[1])}|{mm(b[0])}|{mm(b[1])}' for a, b in zip(points, points[1:])
            ]

        with Database(output) as db, db.candidate() as c:
            names = {i: n['name'] for i, n in enumerate(db.design['nets'])}
            P = next(n for n in names.values() if n.endswith('P'))
            N = next(n for n in names.values() if n.endswith('N'))
            authored = ';'.join(
                track(P, [(2, 8), (28, 8)]) + track(N, [(2, 10), (4, 10), (6, 12), (24, 12), (26, 10), (28, 10)])
            )
            c.route(seconds=1, predicates=1, seed=0)
            with engine.options.scoped(author_copper=authored, author_only=True):
                self.assertEqual(c.polish_copper()['authored'], 6)

            def lengths():
                total = {P: 0.0, N: 0.0}
                for m in c.copper():
                    if not m.drill_nm and names[m.net] in total:
                        total[names[m.net]] += math.hypot(m.x2 - m.x1, m.y2 - m.y1)
                return total

            before = lengths()
            self.assertGreater(before[N] - before[P], 1_500_000)
            with engine.options.scoped(
                pairs=f'{P}|{N}|200000|200000', pair_only=True, pair_split_off=True, pair_match_nm='500000'
            ):
                report = c.polish_copper()
            after = lengths()
            self.assertGreaterEqual(report['pairs_matched'], 1, report)
            self.assertLessEqual(abs(after[N] - after[P]), 500_000, (before, after))
            self.assertAlmostEqual(after[N], before[N], delta=1)
            counts = {}
            for group in c.connectivity().get('groups', []):
                counts[names[group['net']]] = counts.get(names[group['net']], 0) + 1
            self.assertEqual((counts.get(P), counts.get(N)), (1, 1))
            # The bumps go to the side away from N (y < 8 mm).
            self.assertTrue(
                all(min(m.y1, m.y2) <= 8_000_000 for m in c.copper() if names[m.net] == P and not m.drill_nm)
            )

    def test_polish_rails_shifts_a_run_before_narrowing_it(self):
        # Polish with POLISH_RAILS: P (preferred 1.0 mm here) detours below a stub of N that ends at y = 6.5; its
        # run at y = 5.7 is too close to the stub for 1.0 mm. Moved a little away from N it fits, so the whole run
        # becomes 1.0 mm wide instead of getting a neck; both nets stay whole. Without the option the report has
        # none of the rails keys.
        from pcbdc import engine

        output = self.output / 'polish-rails'

        def prefer_wide(data):
            for net in data['nets']:
                if net['name'].endswith('P'):
                    net['preferred_width_nm'] = 1_000_000
            data['semantic_hash'] = ''
            data['semantic_hash'] = hashlib.sha256(canonical(data).encode()).hexdigest()
            return data

        write_bundle('pair_fixture', output, transform=prefer_wide)
        mm = lambda v: round(v * 1e6)

        def track(net, points):
            return [
                f'{net}|F.Cu|200000|{mm(a[0])}|{mm(a[1])}|{mm(b[0])}|{mm(b[1])}' for a, b in zip(points, points[1:])
            ]

        with Database(output) as db, db.candidate() as c:
            names = {i: n['name'] for i, n in enumerate(db.design['nets'])}
            P = next(n for n in names.values() if n.endswith('P'))
            N = next(n for n in names.values() if n.endswith('N'))
            authored = ';'.join(
                track(P, [(2, 8), (5, 8), (5, 5.7), (25, 5.7), (25, 8), (28, 8)])
                + track(N, [(2, 10), (28, 10)])
                + track(N, [(15, 10), (15, 6.5)])
            )
            c.route(seconds=1, predicates=1, seed=0)
            with engine.options.scoped(author_copper=authored, author_only=True):
                plain = c.polish_copper()
            self.assertEqual(plain['authored'], 7)
            self.assertNotIn('shifted_runs', plain)
            with engine.options.scoped(polish_rails='1'):
                report = c.polish_copper()
            self.assertEqual(report['status'], 'polished', report)
            self.assertGreaterEqual(report['shifted_runs'], 1, report)
            run = [
                m
                for m in c.copper()
                if names[m.net] == P and not m.drill_nm and m.y1 == m.y2 and abs(m.x2 - m.x1) >= 15_000_000
            ]
            self.assertEqual(len(run), 1, report)
            self.assertEqual(run[0].width_nm, 1_000_000)
            self.assertLess(run[0].y1, 5_700_000)
            counts = {}
            for group in c.connectivity().get('groups', []):
                counts[names[group['net']]] = counts.get(names[group['net']], 0) + 1
            self.assertEqual((counts.get(P), counts.get(N)), (1, 1))

    def test_polish_rails_large_net_stays_local(self):
        # POLISH_RAILS on a power net of about 970 pieces (two combs of 0.1 mm-pitch teeth): every change checks
        # connectivity around the pieces it replaces, not over the net, so the pass stays well inside its budget
        # (about 0.04 s here, 0.13 s before that check was made local); the net stays whole.
        from pcbdc import engine

        output = self.output / 'polish-rails-large'

        def prefer_wide(data):
            for net in data['nets']:
                if net['name'].endswith('P'):
                    net['preferred_width_nm'] = 1_000_000
            data['semantic_hash'] = ''
            data['semantic_hash'] = hashlib.sha256(canonical(data).encode()).hexdigest()
            return data

        write_bundle('pair_fixture', output, transform=prefer_wide)
        mm = lambda v: round(v * 1e6)

        def track(net, points):
            return [
                f'{net}|F.Cu|200000|{mm(a[0])}|{mm(a[1])}|{mm(b[0])}|{mm(b[1])}' for a, b in zip(points, points[1:])
            ]

        def comb(net, y, tip):
            xs = [round(3 + 0.1 * i, 3) for i in range(241)]
            teeth = [track(net, [(x, y), (x, tip if i % 2 else 2 * y - tip)])[0] for i, x in enumerate(xs)]
            return track(net, [(x, y) for x in xs]) + teeth

        with Database(output) as db, db.candidate() as c:
            names = {i: n['name'] for i, n in enumerate(db.design['nets'])}
            P = next(n for n in names.values() if n.endswith('P'))
            N = next(n for n in names.values() if n.endswith('N'))
            pieces = comb(P, 4.0, 5.5) + comb(P, 15.0, 16.5)
            pieces += (
                track(P, [(2, 8), (2, 4), (3, 4)]) + track(P, [(28, 8), (27, 8), (27, 4)]) + track(P, [(3, 4), (3, 15)])
            )
            pieces += track(N, [(2, 10), (2, 18.5), (28, 18.5), (28, 10)])
            c.route(seconds=1, predicates=1, seed=0)
            with engine.options.scoped(author_copper=';'.join(pieces), author_only=True):
                self.assertEqual(c.polish_copper()['authored_refused'], 0)
            with engine.options.scoped(polish_rails='1'):
                report = c.polish_copper(seconds=30)
            self.assertEqual(report['status'], 'polished', report)
            self.assertFalse(report['truncated'])
            self.assertLess(report['elapsed_s'], 5.0)
            groups = [g for g in c.connectivity().get('groups', []) if names[g['net']] == P]
            self.assertEqual(len(groups), 1)

    def test_cleanup_after_polish_takes_stubs_but_not_a_held_back_partner(self):
        # Polish can leave a track that ends in nothing, so the final cleanup follows it. A partner net held back by
        # pair_defer has only its split track then, joined to no pad yet: that copper must stay until it is routed.
        from pcbdc import engine
        from pcbdc.stages import polish_and_clean

        output = self.output / 'polish-and-clean'
        write_bundle('pair_fixture', output)
        with Database(output) as db:
            names = {i: n['name'] for i, n in enumerate(db.design['nets'])}
            P = next(n for n in names.values() if n.endswith('P'))
            N = next(n for n in names.values() if n.endswith('N'))
            tracks = [(P, 2, 8, 28, 8), (P, 10, 8, 10, 6), (N, 5, 10, 25, 10)]  # joined, a stub, a partner's track
            rows = [(net, 'F.Cu', 200_000, *(v * 10**6 for v in at)) for net, *at in tracks]
            authored = ';'.join('|'.join(map(str, row)) for row in rows)
            left = {}
            for held in ('', N):
                with db.candidate() as c, engine.options.scoped(polish='1', pair_defer=held):
                    c.route(seconds=1, predicates=1, seed=0)
                    with engine.options.scoped(author_copper=authored, author_only=True):
                        self.assertEqual(c.polish_copper()['authored'], 3)
                    operation = {}
                    polish_and_clean(c, operation)
                    left[held] = sorted((names[m.net], m.x1, m.y1, m.x2, m.y2) for m in c.copper())
                    self.assertEqual('cleanup_after_polish' in operation, not held)
                    whole = [g['pads'] for g in c.connectivity()['groups'] if names[g['net']] == P]
                    self.assertEqual([len(pads) for pads in whole], [2])
            self.assertEqual(left[''], [(P, 2_000_000, 8_000_000, 28_000_000, 8_000_000)])
            self.assertIn((N, 5_000_000, 10_000_000, 25_000_000, 10_000_000), left[N])

    def test_local_repair_checked_transaction(self):
        from collections import defaultdict

        from pcbdc.stages import review_iteration

        output = self.output / 'local-repair'
        write_bundle('routing_fixture', output)
        with Database(output) as db, db.candidate() as candidate:
            candidate.route(seconds=1, predicates=1)
            baseline = review_iteration(candidate, output / 'baseline', 1, 'local-baseline')
            self.assertTrue(baseline['accepted'])
            groups = defaultdict(list)
            for group in baseline['check']['connectivity']['groups']:
                groups[group['net']].append(group['pads'])
            parts = next(parts for parts in groups.values() if len(parts) > 1)
            a, b = parts[0][0], parts[1][0]
            physical = baseline['physical_digest']
            candidate.protect_checked_connectivity(
                baseline['check']['connectivity'],
                physical_digest=physical,
                board_sha256=baseline['check']['board_sha256'],
            )
            candidate.save(output / 'before.pcst')
            with self.assertRaisesRegex(NativeError, 'Stale/missing'):
                candidate.local_repair(a, b, physical_digest='0' * 64)
            with self.assertRaises(NativeError):
                candidate.local_repair(a, b, physical_digest=physical, seconds=0.000000001)
            candidate.save(output / 'rollback.pcst')
            self.assertEqual((output / 'before.pcst').read_bytes(), (output / 'rollback.pcst').read_bytes())
            with candidate.fork() as trial:
                operation = trial.local_repair(a, b, physical_digest=physical, seconds=5)
                self.assertTrue(operation['geometry_committed'], operation)
                cleanup = trial.cleanup_copper()
                row = review_iteration(
                    trial,
                    output / 'repaired',
                    2,
                    'local-repaired',
                    previous=baseline,
                    operation=dict(repair=operation, cleanup=cleanup),
                    require_progress=True,
                )
                self.assertTrue(row['accepted'], row.get('selection_reasons', row.get('error')))
                self.assertEqual(row['dangling_copper'], 0)
                with db.candidate(row['checkpoint']) as restored:
                    self.assertEqual(restored.report()['physical_digest'], row['physical_digest'])
                self.assertEqual(candidate.report()['physical_digest'], physical)

    def test_package_ownership_and_transactions(self):
        output = self.output / 'package-contract'
        write_bundle('package_fixture', output)
        from pcbdc.stages import review_iteration

        with Database(output) as db, db.candidate() as c:
            c.route(seconds=5, seed=1)
            source = review_iteration(c, output / 'source', 0, 'source')
            self.assertTrue(source['accepted'])
            self.assertEqual(source['check']['missing_connection_records'], 0)
            owner = next(i for i, v in enumerate(db.design['components']) if v['reference'] == 'J1')
            before = c.report()
            with self.assertRaisesRegex(NativeError, 'fresh checked'):
                c.package_capture([owner])
            self.assertEqual(c.report(), before)
            c.protect_checked_connectivity(
                source['check']['connectivity'],
                physical_digest=source['physical_digest'],
                board_sha256=source['check']['board_sha256'],
            )
            result = c.package_capture([owner])
            plan_id = result['plan_id']
            with self.assertRaisesRegex(NativeError, 'fresh checked'):
                c.package_prepare(plan_id)
            migrated = review_iteration(c, output / 'migrated', 1, 'ownership', previous=source)
            self.assertTrue(migrated['accepted'])
            self.assertEqual(migrated['check']['missing_connection_records'], 0)
            c.protect_checked_connectivity(
                migrated['check']['connectivity'],
                physical_digest=migrated['physical_digest'],
                board_sha256=migrated['check']['board_sha256'],
            )
            prepared = c.package_prepare(plan_id)
            self.assertFalse(prepared['template_cache_hit'])
            self.assertTrue(c.package_prepare(plan_id)['template_cache_hit'])
            pending = c.package_report()
            snapshot = output / 'prepared.pcst'
            c.save(snapshot)
            unsafe = next(p for p in pending['proposals'] if p['precheck'] != 'legal')
            before = c.report()
            c.save(output / 'before-rejection.pcst')
            with self.assertRaisesRegex(NativeError, 'exact copper'):
                c.package_apply(unsafe['token'])
            self.assertEqual(c.report(), before)
            c.save(output / 'after-rejection.pcst')
            self.assertEqual(
                (output / 'before-rejection.pcst').read_bytes(), (output / 'after-rejection.pcst').read_bytes()
            )
            safe = next(
                p for p in pending['proposals'] if p['precheck'] == 'legal' and p['label'].startswith('via-bridge')
            )
            c.package_apply(safe['token'])
            final = review_iteration(c, output / 'replaced', 2, 'replacement', previous=migrated)
            self.assertTrue(final['accepted'])
            self.assertEqual(final['check']['missing_connection_records'], 0)
            owned = c.package_report()['plans'][0]['owned_copper']
            self.assertGreaterEqual(sum(bool(m['drill_nm']) for m in owned), 2)
            with db.candidate(snapshot) as restored:
                self.assertEqual(restored.package_report(), pending)
                restored.package_apply(safe['token'])
                self.assertEqual([m.dictionary() for m in restored.copper()], [m.dictionary() for m in c.copper()])
                self.assertEqual(restored.package_report(), c.package_report())
            c.protect_checked_connectivity(
                final['check']['connectivity'],
                physical_digest=final['physical_digest'],
                board_sha256=final['check']['board_sha256'],
            )
            c.package_prepare(plan_id)
            far = next(i for i, v in enumerate(db.design['components']) if v['reference'] == 'X_FAR')
            pose = c.poses()[far]
            pose.x += 100000
            c.set_pose(far, pose)
            self.assertTrue(c.package_report()['plans'][0]['template_reusable'])
            before = c.report()
            with self.assertRaisesRegex(NativeError, 'owned package'):
                c.route(seconds=5, seed=1, fresh=True)
            self.assertEqual(c.report(), before)
            c.route(seconds=5, seed=1)
            changed = review_iteration(c, output / 'far-change', 3, 'far-change', previous=final)
            self.assertTrue(changed['accepted'])
            c.protect_checked_connectivity(
                changed['check']['connectivity'],
                physical_digest=changed['physical_digest'],
                board_sha256=changed['check']['board_sha256'],
            )
            self.assertTrue(c.package_prepare(plan_id)['template_cache_hit'])
            near = next(i for i, v in enumerate(db.design['components']) if v['reference'] == 'X_NEAR')
            pose = c.poses()[near]
            pose.x += 100000
            c.set_pose(near, pose)
            self.assertFalse(c.package_report()['plans'][0]['template_reusable'])
            self.assertTrue(all(not p['transaction_current'] for p in c.package_report()['proposals']))
            before = c.report()
            with self.assertRaisesRegex(NativeError, 'current exact copper'):
                c.package_apply(c.package_report()['proposals'][0]['token'])
            self.assertEqual(c.report(), before)

    def test_m2_evaluator_contract(self):
        def partitions(groups):
            return {tuple(g['pads']) for g in groups}

        output = self.output / 'm2'
        write_bundle('access_fixture', output / 'access')
        with Database(output / 'access') as db, db.candidate() as cached, db.candidate() as reference:
            options = dict(seconds=5, expansions=250000, predicates=5000000, seed=1)
            result = cached.route(**options)
            baseline = reference.route(**options, cache=False)
            self.assertEqual(result['outcome'], 'complete')
            self.assertEqual(result['joint_access']['compatible_groups'], 1)
            self.assertEqual(result['unresolved_pads'], 0)
            self.assertEqual([c.dictionary() for c in cached.copper()], [c.dictionary() for c in reference.copper()])
            self.assertEqual(
                partitions(result['connectivity']['groups']), partitions(baseline['connectivity']['groups'])
            )
            board = output / 'access' / 'complete.kicad_pcb'
            export_kicad(cached, board)
            checked_board = check_kicad(board)
            self.assertEqual(checked_board['physical_errors'], 0)
            self.assertEqual(checked_board['missing_connection_records'], 0)
            self.assertEqual(
                partitions(cached.connectivity()['groups']), partitions(checked_board['connectivity']['groups'])
            )
            with db.candidate() as partial:
                report = partial.route(**dict(options, expansions=1))
                self.assertEqual(report['termination'], 'expansion-budget')
                board = output / 'access' / 'partial.kicad_pcb'
                export_kicad(partial, board)
                verified = check_kicad(board)
                self.assertEqual(verified['physical_errors'], 0)
                self.assertEqual(
                    partitions(partial.connectivity()['groups']), partitions(verified['connectivity']['groups'])
                )
            for budget, termination in ((dict(predicates=1), 'predicate-budget'), (dict(seconds=0.000001), 'deadline')):
                with db.candidate() as partial:
                    self.assertEqual(partial.route(**dict(options, **budget))['termination'], termination)
            with Cancellation() as token, db.candidate() as cancelled:
                token.request()
                stopped = cancelled.route(**options, cancel=token)
                self.assertEqual(stopped['termination'], 'cancelled')
                self.assertEqual(len(cancelled.copper()), 0)
                self.assertEqual(cancelled.route(**options)['outcome'], 'complete')
        for name in ('routing_obstacle_fixture', 'routing_keepout_fixture'):
            bundle = output / name
            write_bundle(name, bundle)
            with Database(bundle) as db, db.candidate() as parent:
                index = next(i for i, c in enumerate(db.design['components']) if c['reference'] == 'R0')
                pose = parent.poses()[index]
                pose.y = 5000000
                parent.set_pose(index, pose)
                self.assertEqual(parent.route(**options)['outcome'], 'complete')
                with parent.fork() as changed, db.candidate() as fresh:
                    pose.y = 10000000
                    changed.set_pose(index, pose)
                    fresh.set_pose(index, pose)
                    result = changed.route(**options)
                    reference = fresh.route(**options, cache=False)
                    self.assertEqual(result['outcome'], 'complete')
                    self.assertEqual(reference['outcome'], 'complete')
                    self.assertIn(0, result['invalidated_nets'])
                    if name == 'routing_keepout_fixture':
                        self.assertIn(1, result['invalidated_nets'])
                    else:
                        self.assertGreater(result['inherited_copper'], 0)
                    self.assertEqual(changed.report()['physical_digest'], fresh.report()['physical_digest'])
                    board = bundle / 'changed.kicad_pcb'
                    export_kicad(changed, board)
                    verified = check_kicad(board)
                    self.assertEqual(verified['missing_connection_records'], 0)
                    self.assertEqual(verified['physical_errors'], 0)
                    self.assertEqual(
                        partitions(changed.connectivity()['groups']), partitions(verified['connectivity']['groups'])
                    )
                    snapshot = bundle / 'changed.pcst'
                    changed.save(snapshot)
                    with db.candidate(snapshot) as restored:
                        self.assertEqual(
                            restored.report()['routing']['routing_state_digest'], result['routing_state_digest']
                        )
                        self.assertEqual(restored.report()['routing']['invalidated_nets'], result['invalidated_nets'])
        write_bundle('plane_fixture', output / 'plane')
        with Database(output / 'plane') as db, db.candidate() as candidate:
            plane = db.design['planes'][0]
            self.assertTrue(plane['requires_fill_verification'])
            self.assertFalse(db.design['layers'][plane['layer']]['routing'])
            # Stop before routing ground, so only checked fill may connect its
            # PTH terminals; an SMD terminal has no implicit plane connection.
            candidate.route(seconds=5, expansions=1, predicates=1000000)
            board = output / 'plane' / 'partial-plane.kicad_pcb'
            export_kicad(candidate, board)
            result = check_kicad(board)
            self.assertTrue(result['planes_verified'])
            self.assertEqual(result['physical_errors'], 0)
            ground = [i for i, p in enumerate(db.design['pads']) if p['net'] == plane['net']]
            self.assertEqual(len(ground), 3)
            groups = partitions(result['connectivity']['groups'])
            self.assertIn(tuple(ground[:2]), groups)
            self.assertIn((ground[2],), groups)
            native = partitions(candidate.connectivity()['groups'])
            self.assertTrue(all((p,) in native for p in ground))
