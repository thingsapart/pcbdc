# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The engine: the native place-and-route library, and the only Python file that talks to it.

The engine is one shared library (native/, built with cmake). A `Database` opens one compiled bundle (the
directory `pcbdc compile` writes) read-only. A `Candidate` is one board state on top of it: component poses,
copper and plans. Candidates are copy-on-write, so `fork()` is cheap and a search can hold many of them. Each
method runs one whole step in the engine (place, plan, route, repair) and most return the engine's JSON report
as a dict.

    from pcbdc.engine import Database

    with Database('build/board') as db, db.candidate() as candidate:
        candidate.place(seed=1)
        candidate.route(seconds=60, seed=1)
        candidate.save('build/board/routed.pcst')  # reopen later: db.candidate('build/board/routed.pcst')
        print(candidate.report()['routing'])

Named engine settings live in `options`: `engine.options.set(route_layer='F.Cu')`, `with engine.options.scoped(...)`.
Worker processes that open the same bundle again and again use `open_database` and `fork_candidate`.

Parts
  1  Errors
  2  Database, Candidate, Cancellation
  3  Engine options
  4  Database reuse in worker processes
  5  C structures and option codes
  6  Loading the library
  7  The C function table
"""

from __future__ import annotations

import atexit
import ctypes as C
import hashlib
import json
import math
import os
import sys
import tempfile
import threading
import weakref
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, TypeAlias

from pcbdc.project import digest, file_digest
from pcbdc.project import build_root, cache_root

if TYPE_CHECKING:
    from typing import Self

    from pcbdc.board import Report
    from pcbdc.compiler import Design

OptionValue: TypeAlias = str | int | float | bool | None  # an engine option's value; None unsets the option
Halos: TypeAlias = Mapping[int, int] | Iterable[tuple[int, int]]  # {component index: extra clearance in nm}

# ---- Part 1: errors ----


class NativeError(RuntimeError):
    """The engine failed or refused a call, or the library does not fit; the message says which."""


class UnsupportedError(NativeError):
    """The engine does not support this design or request (its message started 'unsupported: ')."""

    outcome: ClassVar[str] = 'unsupported'


# ---- Part 2: Database, Candidate, Cancellation ----


class Database:
    """One compiled bundle, opened read-only in the engine; the source of candidates.

    `path` is the bundle directory, `manifest` its bundle.json and `lib` the loaded library. The bundle's
    files are checked against the digests in the manifest before the engine opens them.
    """

    def __init__(self, bundle: Path | str, *, native_library: Path | str | None = None) -> None:
        self.path = Path(bundle).resolve()
        self.manifest = json.loads((self.path / 'bundle.json').read_text())
        if self.manifest['major'] != 1 or self.manifest['design'] != 'design.pcir':
            raise NativeError('Unsupported bundle manifest')
        data = (self.path / 'design.pcir').read_bytes()
        if hashlib.sha256(data).hexdigest() != self.manifest['sha256']:
            raise NativeError('Bundle binary digest mismatch')
        self.lib = library(native_library)
        self._lock = threading.RLock()
        self._pointer = checked(self.lib, self.lib.pcbdc_open(str(self.path / 'design.pcir').encode()))
        self._finalizer = weakref.finalize(self, self.lib.pcbdc_close, self._pointer)

    @cached_property
    def design(self) -> Design:
        """The bundle's design.json as a dict, read once and checked against the manifest's digest."""
        raw = (self.path / 'design.json').read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.manifest['json_sha256']:
            raise NativeError('Bundle JSON digest mismatch')
        return json.loads(raw)

    def candidate(self, snapshot: Path | str | None = None) -> Candidate:
        """Returns a new Candidate: the design's initial state, or the state saved in the checkpoint `snapshot`."""
        with self._lock:
            if not self._finalizer.alive:
                raise NativeError('Database is closed')
            pointer = (
                self.lib.pcbdc_create(self._pointer)
                if snapshot is None
                else self.lib.pcbdc_restore(self._pointer, str(Path(snapshot).resolve()).encode())
            )
            return Candidate(self, checked(self.lib, pointer))

    def close(self) -> None:
        """Closes the native database now instead of at garbage collection; returns None."""
        with self._lock:
            self._finalizer()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Candidate:
    """One board state on a Database: component poses, copper and plans. Made by Database.candidate() or fork().

    component_count, pad_count and net_count are the sizes that index arguments are checked against. Lengths
    are in nm. Arguments are checked before the engine is called: a budget or index out of range raises
    ValueError (IndexError in set_pose). A call that the loaded library does not have raises NativeError, and
    so does any failure in the engine. A candidate runs one native call at a time (each method takes its lock).
    """

    def __init__(self, database: Database, pointer: int) -> None:
        self.database, self.lib = database, database.lib
        self._pointer = pointer
        self._lock = threading.RLock()
        self._finalizer = weakref.finalize(self, self.lib.pcbdc_drop, pointer)
        counts = (C.c_uint32 * 3)()
        checked(self.lib, self.lib.pcbdc_counts(pointer, counts, len(counts)), status=True)
        self.component_count, self.pad_count, self.net_count = counts

    def _alive(self):
        if not self._finalizer.alive:
            raise NativeError('Candidate is closed')

    # ---- State and reports ----

    def fork(self) -> Candidate:
        """Copies this state without copying its data (pcbdc_fork); returns the new, independent Candidate."""
        with self._lock:
            self._alive()
            return Candidate(self.database, checked(self.lib, self.lib.pcbdc_fork(self._pointer)))

    def save(self, path: Path | str) -> None:
        """Writes this state to the checkpoint file `path`, which Database.candidate(path) reopens; returns None."""
        with self._lock:
            self._alive()
            checked(self.lib, self.lib.pcbdc_save(self._pointer, str(Path(path).resolve()).encode()), status=True)

    def close(self) -> None:
        """Frees the native candidate now instead of at garbage collection; later calls raise NativeError."""
        with self._lock:
            self._finalizer()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def report(self) -> Report:
        """Returns the engine's JSON report of this state as a dict, with routing and package reports as sections."""
        with self._lock:
            self._alive()
            report = json.loads(checked(self.lib, self.lib.pcbdc_report(self._pointer)))
            report['routing'] = json.loads(checked(self.lib, self.lib.pcbdc_routing_report(self._pointer)))
            report['packages'] = json.loads(checked(self.lib, self.lib.pcbdc_package_report(self._pointer)))
            report['package_access'] = json.loads(
                checked(self.lib, self.lib.pcbdc_package_access_report(self._pointer))
            )
            return report

    def benchmark(self, repeats: int = 10000) -> Report:
        """Times `repeats` forks, wire-length sums and pad queries; returns the engine's JSON report as a dict."""
        if not isinstance(repeats, int) or not 0 < repeats <= 10_000_000:
            raise ValueError('Benchmark repeats outside native budget')
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_benchmark(self._pointer, repeats)))

    # ---- Placement ----

    def set_pose(self, index: int, pose: Pose | Mapping[str, Any]) -> None:
        """Moves component `index` to `pose`, a Pose or a dict of its fields (pcbdc_set_pose); returns None."""
        if not isinstance(index, int) or not 0 <= index < self.component_count:
            raise IndexError('Component index out of range')
        if not isinstance(pose, Pose):
            pose = Pose(**pose)
        with self._lock:
            self._alive()
            checked(self.lib, self.lib.pcbdc_set_pose(self._pointer, index, pose), status=True)

    def place(self, *, seconds: float = 10.0, seed: int = 0) -> Report:
        """Runs the basic seeded placer and legalizer (pcbdc_place); returns the engine's JSON report as a dict."""
        if not 0 < seconds <= 3600 or not isinstance(seed, int) or not 0 <= seed < 2**64:
            raise ValueError('Invalid placement budget/seed')
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_place(self._pointer, seconds, seed)))

    def place_joint(
        self,
        *,
        seconds: float = 30.0,
        seed: int = 0,
        starts: int = 4,
        moves: int = 0,
        boosts: Iterable[tuple[int, int, float]] = (),
        escape_scale_pct: int = 0,
        halos: Halos = (),
        hard_halos: Halos = (),
        inflation_pct: int = 0,
        route_demand: float = 0.0,
        bin_density: float = 0.0,
        bin_target: float = 0.7,
        frozen: Iterable[int] = (),
    ) -> Report:
        """Runs the joint placer (pcbdc_place_joint); returns the engine's JSON report as a dict.

        It is a seeded multi-start smooth placement, followed by exact legalization and annealing of the legal result.
        moves > 0 bounds the annealing by operations instead of time. boosts: (pad, pad, factor) triples whose pull is
        strengthened. halos and hard_halos: {component index: extra clearance in nm}, preferred and enforced. frozen:
        component indices held at their current pose for this call (scoped re-placement).
        """
        if (
            not 0 < seconds <= 3600
            or not isinstance(seed, int)
            or not 0 <= seed < 2**64
            or type(starts) is not int
            or not 1 <= starts <= 64
        ):
            raise ValueError('Invalid joint placement budget/seed/starts')
        with self._lock:
            self._alive()
            if type(moves) is not int or not 0 <= moves <= 1_000_000_000:
                raise ValueError('Invalid joint placement move budget')
            if type(escape_scale_pct) is not int or not 0 <= escape_scale_pct <= 400:
                raise ValueError('Invalid escape halo scale')
            if type(inflation_pct) is not int or not 0 <= inflation_pct <= 400:
                raise ValueError('Invalid inflation scale')
            if not 0 <= route_demand <= 10_000:
                raise ValueError('Invalid route-demand weight')
            if not 0 <= bin_density <= 1e6 or not 0 < bin_target <= 1:
                raise ValueError('Invalid bin density settings')
            halos = sorted(dict(halos).items())
            if any(
                type(i) is not int or not 0 <= i < self.component_count or not 0 <= nm <= 3_000_000 for i, nm in halos
            ):
                raise ValueError('Invalid placement halo feedback')
            halo_parts = (C.c_uint32 * len(halos))(*[i for i, _ in halos])
            halo_nm = (C.c_int64 * len(halos))(*[int(nm) for _, nm in halos])
            boosts = list(boosts)
            pads = (C.c_uint32 * (2 * len(boosts)))(*[p for a, b, _ in boosts for p in (a, b)])
            factors = (C.c_double * len(boosts))(*[f for _, _, f in boosts])
            hard_halos = sorted(dict(hard_halos).items())
            if any(
                type(i) is not int or not 0 <= i < self.component_count or not 0 <= nm <= 10_000_000
                for i, nm in hard_halos
            ):
                raise ValueError('Invalid hard placement clearance')
            arguments = (
                self._pointer,
                seconds,
                seed,
                starts,
                moves,
                pads,
                factors,
                len(boosts),
                escape_scale_pct,
                halo_parts,
                halo_nm,
                len(halos),
                inflation_pct,
                float(route_demand),
                float(bin_density),
                float(bin_target),
            )
            frozen = sorted(set(frozen))
            if any(type(i) is not int or not 0 <= i < self.component_count for i in frozen):
                raise ValueError('Invalid frozen placement parts')
            if frozen:
                operation = self.lib.pcbdc_place_joint_frozen
                hard_parts = (C.c_uint32 * len(hard_halos))(*[i for i, _ in hard_halos])
                hard_nm = (C.c_int64 * len(hard_halos))(*[int(nm) for _, nm in hard_halos])
                frozen_parts = (C.c_uint32 * len(frozen))(*frozen)
                return json.loads(
                    checked(
                        self.lib, operation(*arguments, hard_parts, hard_nm, len(hard_halos), frozen_parts, len(frozen))
                    )
                )
            if hard_halos:
                operation = self.lib.pcbdc_place_joint_clearance
                hard_parts = (C.c_uint32 * len(hard_halos))(*[i for i, _ in hard_halos])
                hard_nm = (C.c_int64 * len(hard_halos))(*[int(nm) for _, nm in hard_halos])
                return json.loads(checked(self.lib, operation(*arguments, hard_parts, hard_nm, len(hard_halos))))
            return json.loads(checked(self.lib, self.lib.pcbdc_place_joint(*arguments)))

    def placement_report(self) -> Report:
        """Audits the current placement on a copy, moving nothing; returns the engine's JSON report as a dict."""
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_placement_report(self._pointer)))

    def placement_clusters(self) -> Report:
        """The placer's clusters (an owner and the small parts that move rigidly with it) under the current engine
        options: {'clustering': bool, 'clusters': [{'owner': i, 'members': [j, ...]}]}. Moves nothing."""
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_placement_clusters(self._pointer)))

    def joint_report(self, *, moves: int = 0, seed: int = 0) -> Report:
        """Evaluates the joint placement objective term by term; returns the engine's JSON report as a dict.

        moves > 0 also times that many random incremental evaluations.
        """
        if type(moves) is not int or not 0 <= moves <= 10_000_000:
            raise ValueError('Invalid joint benchmark moves')
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_joint_report(self._pointer, moves, seed)))

    # ---- Package access: the first copper at each package terminal ----

    def access_audit(self, *, seconds: float = 30) -> Report:
        """Read-only census of package ports and their first blockers; returns the engine's JSON report as a dict.

        Neither a plan nor proof that the board can be routed.
        """
        if isinstance(seconds, bool) or not 0 < seconds <= 120:
            raise ValueError('Invalid access audit budget')
        operation = self.lib.pcbdc_access_audit
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, operation(self._pointer, seconds)))

    def package_access_audit(self, *, seconds: float = 30) -> Report:
        """Read-only search for exact access paths at package terminals; returns the engine's JSON report as a dict."""
        if isinstance(seconds, bool) or not 0 < seconds <= 120:
            raise ValueError('Invalid package access budget')
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_package_access_audit(self._pointer, seconds)))

    def package_access_realize(
        self,
        *,
        seconds: float = 30,
        trial_transition_banks: bool = False,
        trial_conflict_nodes: int = 0,
        plane_taps_first: bool = False,
        diagnostics: str = 'full',
        fanout_distance_multiplier: float = 1.0,
        pads: Iterable[int] | None = None,
    ) -> Report:
        """Lays and commits access copper at package terminals; returns the engine's JSON report as a dict.

        Access copper is an escape, a fanout via or a plane tap; the report has 'state' and 'diagnosis'. pads limits the
        call to those terminals. plane_taps_first lets terminals of plane nets try an exact plane tap first.
        diagnostics='summary' leaves the alternatives' geometry out of the report. trial_conflict_nodes (a conflict
        search budget) and trial_transition_banks are experimental and exclude each other. fanout_distance_multiplier
        scales the optional fanout stand-off, never pad or via sizes or clearances.
        """
        if diagnostics not in ('full', 'summary'):
            raise ValueError('Expected full or summary access diagnostics')
        if pads is not None:
            pads = list(pads)
            if not pads or any(type(p) is not int or not 0 <= p < self.pad_count for p in pads):
                raise ValueError('Invalid access scope pads')
            if fanout_distance_multiplier != 1:
                raise ValueError('Scoped access realization uses the default fanout distance')
            flags = (
                int(plane_taps_first) | (2 if diagnostics == 'summary' else 0) | (4 if trial_transition_banks else 0)
            )
            raw = (C.c_uint32 * len(pads))(*pads)
            with self._lock:
                self._alive()
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_access_realize_pads(
                            self._pointer, seconds, trial_conflict_nodes, flags, raw, len(pads)
                        ),
                    )
                )
        if type(plane_taps_first) is not bool:
            raise ValueError('Invalid plane tap policy')
        if isinstance(seconds, bool) or not 0 < seconds <= 120:
            raise ValueError('Invalid package access budget')
        if type(trial_transition_banks) is not bool:
            raise ValueError('Invalid experimental access policy')
        if type(trial_conflict_nodes) is not int or not 0 <= trial_conflict_nodes <= 128:
            raise ValueError('Invalid conflict search budget')
        if trial_conflict_nodes and trial_transition_banks:
            raise ValueError('Choose one experimental access policy')
        if (
            isinstance(fanout_distance_multiplier, bool)
            or not isinstance(fanout_distance_multiplier, (int, float))
            or not math.isfinite(fanout_distance_multiplier)
            or not 0.5 <= fanout_distance_multiplier <= 3
        ):
            raise ValueError('Invalid fanout distance multiplier')
        with self._lock:
            self._alive()
            if fanout_distance_multiplier != 1:
                if diagnostics == 'full' and plane_taps_first and trial_transition_banks:
                    raise ValueError('Invalid plane tap policy')
                flags = (
                    int(plane_taps_first)
                    | (2 if diagnostics == 'summary' else 0)
                    | (4 if trial_transition_banks else 0)
                )
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_access_realize_scaled(
                            self._pointer, seconds, trial_conflict_nodes, flags, fanout_distance_multiplier
                        ),
                    )
                )

            if diagnostics == 'summary':
                flags = int(plane_taps_first) | 2 | (4 if trial_transition_banks else 0)
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_access_realize_policy(
                            self._pointer, seconds, trial_conflict_nodes, flags
                        ),
                    )
                )
            operation = (
                self.lib.pcbdc_package_access_realize_transitions
                if trial_transition_banks
                else self.lib.pcbdc_package_access_realize
            )
            if plane_taps_first:
                if type(plane_taps_first) is not bool or trial_transition_banks:
                    raise ValueError('Invalid plane tap policy')
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_access_realize_policy(self._pointer, seconds, trial_conflict_nodes, 1),
                    )
                )
            if trial_conflict_nodes:
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_access_realize_conflicts(self._pointer, seconds, trial_conflict_nodes),
                    )
                )
            return json.loads(checked(self.lib, operation(self._pointer, seconds)))

    def package_access_feedback(self, failed_pads: Iterable[int], *, seconds: float = 5, nodes: int = 32) -> Report:
        """Reworks access copper around terminals that routing failed on; returns the engine's JSON report as a dict.

        At most 64 terminals, within `seconds` and `nodes` search nodes; all or nothing.
        """
        pads = list(failed_pads)
        if not 1 <= len(pads) <= 64 or any(type(p) is not int or not 0 <= p < 2**32 for p in pads):
            raise ValueError('Expected one to 64 failed physical terminal IDs')
        if isinstance(seconds, bool) or not 0 < seconds <= 30:
            raise ValueError('Invalid access feedback budget')
        if type(nodes) is not int or not 1 <= nodes <= 128:
            raise ValueError('Invalid access feedback node budget')
        raw = (C.c_uint32 * len(pads))(*pads)
        with self._lock:
            self._alive()
            return json.loads(
                checked(self.lib, self.lib.pcbdc_package_access_feedback(self._pointer, raw, len(pads), seconds, nodes))
            )

    def access_conflict_graph(
        self, records: Iterable[tuple[int, int, Mapping[str, Any]]], *, seconds: float = 10
    ) -> Report:
        """Read-only: finds which access alternatives conflict; returns the engine's JSON report as a dict.

        A record is (alternative, terminal, copper dict). Records of one terminal are choices, not simultaneous copper.
        """
        records = list(records)
        if not records or len(records) > 100000 or not 0 < seconds <= 30:
            raise ValueError('Invalid finite access conflict query')
        metal = (Copper * len(records))(*(Copper(**row[2]) for row in records))
        alternatives = (C.c_uint32 * len(records))(*(row[0] for row in records))
        terminals = (C.c_uint32 * len(records))(*(row[1] for row in records))
        with self._lock:
            self._alive()
            return json.loads(
                checked(
                    self.lib,
                    self.lib.pcbdc_access_conflict_graph(
                        self._pointer, metal, alternatives, terminals, len(records), seconds
                    ),
                )
            )

    def package_access_negotiate(self, plan_id: int, root_pad: int, target_pad: int, *, seconds: float = 30) -> Report:
        """Makes room for the access of `target_pad` inside a package plan; returns the engine's JSON report as a dict.

        Reserves that access, then reroutes around it the copper that plan `plan_id` owns at `root_pad`, a terminal of
        another net. All or nothing.
        """
        if type(plan_id) is not int or not 0 < plan_id < 2**64:
            raise ValueError('Invalid package plan ID')
        if any(type(p) is not int or not 0 <= p < self.pad_count for p in (root_pad, target_pad)):
            raise ValueError('Invalid bank terminal')
        if isinstance(seconds, bool) or not 0 < seconds <= 30:
            raise ValueError('Invalid joint bank budget')
        with self._lock:
            self._alive()
            return json.loads(
                checked(
                    self.lib,
                    self.lib.pcbdc_package_access_negotiate(self._pointer, plan_id, root_pad, target_pad, seconds),
                )
            )

    def package_access_replace(self, token: str, *, seconds: float = 30) -> Report:
        """Applies package proposal `token` and realizes access again; returns the engine's JSON report as a dict.

        One transaction, undone on failure. Check the board independently afterwards.
        """
        if not isinstance(token, str) or len(token) != 64 or any(c not in '0123456789abcdef' for c in token):
            raise ValueError('Invalid package proposal token')
        if isinstance(seconds, bool) or not 0 < seconds <= 120:
            raise ValueError('Invalid package access budget')
        with self._lock:
            self._alive()
            return json.loads(
                checked(self.lib, self.lib.pcbdc_package_access_replace(self._pointer, token.encode(), seconds))
            )

    def package_capture(self, components: Iterable[int], *, seconds: float = 5, include_vias: bool = False) -> Report:
        """Takes the copper at these components into a package plan; returns the engine's JSON report as a dict.

        At most 16 components; include_vias also takes their attached vias. The report has the new 'plan_id'. Check the
        board independently afterwards.
        """
        components = list(components)
        if (
            not components
            or len(components) > 16
            or any(type(i) is not int or not 0 <= i < self.component_count for i in components)
        ):
            raise ValueError('Invalid package component scope')
        if isinstance(seconds, bool) or not 0 < seconds <= 30:
            raise ValueError('Invalid package budget')
        indices = (C.c_uint32 * len(components))(*components)
        with self._lock:
            self._alive()
            if include_vias:
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_capture_escapes(self._pointer, indices, len(components), seconds),
                    )
                )
            return json.loads(
                checked(self.lib, self.lib.pcbdc_package_capture(self._pointer, indices, len(components), seconds))
            )

    def package_prepare(self, plan_id: int, *, seconds: float = 5, targets: Iterable[int] | None = None) -> Report:
        """Generates bounded local alternatives for a package plan; returns the engine's JSON report as a dict.

        targets limits them to those pads.
        """
        if type(plan_id) is not int or not 0 < plan_id < 2**64:
            raise ValueError('Invalid package plan ID')
        if isinstance(seconds, bool) or not 0 < seconds <= 30:
            raise ValueError('Invalid package budget')
        with self._lock:
            self._alive()
            if targets is not None:
                targets = list(targets)
                if (
                    not targets
                    or len(targets) > self.pad_count
                    or any(type(p) is not int or not 0 <= p < self.pad_count for p in targets)
                ):
                    raise ValueError('Invalid package template target scope')
                pads = (C.c_uint32 * len(targets))(*targets)
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_package_prepare_targets(self._pointer, plan_id, pads, len(targets), seconds),
                    )
                )
            return json.loads(checked(self.lib, self.lib.pcbdc_package_prepare(self._pointer, plan_id, seconds)))

    def package_apply(self, token: str, *, seconds: float = 5) -> Report:
        """Replaces a package plan's copper by proposal `token`, atomically; returns the engine's JSON report as a dict.

        Check the board independently afterwards.
        """
        if not isinstance(token, str) or len(token) != 64 or any(c not in '0123456789abcdef' for c in token):
            raise ValueError('Invalid package proposal token')
        if isinstance(seconds, bool) or not 0 < seconds <= 30:
            raise ValueError('Invalid package budget')
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_package_apply(self._pointer, token.encode(), seconds)))

    def package_report(self) -> Report:
        """Returns the engine's JSON report of package plans and the copper they own as a dict."""
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_package_report(self._pointer)))

    # ---- Global plan ----

    def global_plan(
        self,
        *,
        grid_nm: int = 100000,
        seconds: float = 5.0,
        expansions: int = 100000000,
        seed: int = 0,
        iterations: int = 8,
        connection_expansions: int = 1000000,
        cache_directory: Path | str | None = None,
        planner: str = 'mst',
        diagnostics: str = 'full',
    ) -> Report:
        """Plans a coarse path on a grid for every open connection; returns the engine's JSON report as a dict.

        A plan guides route(guided=True); it is neither copper nor proof of connectivity. planner: 'mst' (the default);
        'mst-realize', which publishes the plan as exact allocations that guided routing commits first; 'mst-evict',
        which may cross other nets' copper, reports the nets to evict and commits nothing; 'coordinated' and
        'negotiated', and their '-repair' forms, which keep the copper already routed. diagnostics 'final' or 'summary'
        shrink the report of the coordinated and negotiated planners. cache_directory holds derived data, verified
        before reuse.
        """
        if (
            grid_nm not in (50000, 100000, 200000)
            or not 0 < seconds <= 3600
            or not 0 < expansions <= 100000000
            or not 0 <= seed < 2**64
            or not 0 < iterations <= 100
            or not 0 < connection_expansions <= 1000000
        ):
            raise ValueError('Invalid global routing options')
        if grid_nm == 50000 and planner not in ('mst-realize', 'mst-evict'):
            raise ValueError('50 um planning pitch is available for the realized MST planner only')
        options = GlobalOptions(grid_nm, seconds, expansions, seed, iterations, connection_expansions)
        directory = None if cache_directory is None else str(Path(cache_directory).resolve()).encode()
        if planner not in (
            'mst',
            'mst-realize',
            'mst-evict',
            'coordinated',
            'coordinated-repair',
            'negotiated',
            'negotiated-repair',
        ):
            raise ValueError('Unknown global planner')
        if diagnostics not in ('full', 'final', 'summary'):
            raise ValueError('Expected full, final or summary planner diagnostics')
        if diagnostics != 'full' and planner == 'mst':
            raise ValueError('Compact diagnostics require a coordinated or negotiated planner')
        negotiated = planner.startswith('negotiated')
        if planner in ('mst-realize', 'mst-evict'):
            # mst-realize publishes the plan as exact allocations; the diagnostics mode does not apply to it
            # (there is no coordination data). mst-evict is the diagnostic plan that may cross other nets'
            # copper and reports evicted_nets; it publishes no allocations.
            operation = (
                self.lib.pcbdc_global_plan_evict if planner == 'mst-evict' else self.lib.pcbdc_global_plan_realize
            )
            with self._lock:
                self._alive()
                return json.loads(checked(self.lib, operation(self._pointer, options, directory)))
        operation = (
            self.lib.pcbdc_negotiated_plan
            if negotiated
            else self.lib.pcbdc_global_plan
            if planner == 'mst'
            else self.lib.pcbdc_coordinated_replan
            if planner == 'coordinated-repair'
            else self.lib.pcbdc_coordinated_plan
        )
        with self._lock:
            self._alive()
            if diagnostics != 'full':
                mode = self.lib.pcbdc_coordinated_plan_mode
                return json.loads(
                    checked(
                        self.lib,
                        mode(
                            self._pointer,
                            options,
                            directory,
                            int(planner.endswith('-repair')),
                            int(negotiated),
                            1 if diagnostics == 'final' else 2,
                        ),
                    )
                )
            if negotiated:
                return json.loads(
                    checked(self.lib, operation(self._pointer, options, directory, int(planner.endswith('-repair'))))
                )
            return json.loads(checked(self.lib, operation(self._pointer, options, directory)))

    def global_guides(self, *, summary: bool = False) -> Report:
        """Returns the current global plan as a dict (the engine's JSON); summary=True leaves out the geometry.

        How much geometry a plan keeps is chosen by global_plan(diagnostics=...). Changes nothing.
        """
        with self._lock:
            self._alive()
            operation = self.lib.pcbdc_global_summary if summary else self.lib.pcbdc_global_guides
            return json.loads(checked(self.lib, operation(self._pointer)))

    # ---- Detailed routing ----

    def route(
        self,
        *,
        seconds: float = 1.0,
        expansions: int = 100000,
        predicates: int = 1000000,
        grid_nm: int = 100000,
        seed: int = 0,
        via_cost_nm: int = 2000000,
        fresh: bool = False,
        cache: bool = True,
        cancel: Cancellation | None = None,
        guided: bool = False,
        repair: bool = False,
        priority_only: bool = False,
        backbone_only: bool = False,
        repair_trials: int = 0,
        repair_nets: int = 0,
        net_order: str = 'hash',
        repair_mode: str = 'blockers',
        search_flags: int = 0,
    ) -> Report:
        """Routes copper for the pads still unconnected, within the budgets; returns the engine's JSON report as a dict.

        Copper from an earlier call with the same placement and settings is kept and extended; fresh=True or cache=False
        start again, and cache=False also bypasses the engine's caches. guided=True follows the global plan; repair=True
        (guided only) may then rip up and reroute nets that block others, steered by repair_trials, repair_nets and
        repair_mode (REPAIR_MODES). priority_only routes only nets with a declared priority, backbone_only only nets
        that need a real copper backbone; both are unguided. net_order (NET_ORDERS) orders nets of equal priority.
        search_flags adds values of SEARCH_FLAGS. cancel is a Cancellation; a cancelled call keeps the copper committed
        so far.
        """
        if (
            not 0 < seconds <= 3600
            or not 0 < expansions <= 100000000
            or not 0 < predicates <= 1000000000
            or not 25000 <= grid_nm <= 1000000
            or not 0 <= seed < 2**64
        ):
            raise ValueError('Invalid routing budget')
        if not isinstance(via_cost_nm, int) or not 0 < via_cost_nm <= 10**12:
            raise ValueError('Invalid via cost')
        if (
            not 0 <= repair_trials <= 10000
            or not 0 <= repair_nets <= 16
            or net_order not in NET_ORDERS
            or repair_mode not in REPAIR_MODES
        ):
            raise ValueError('Invalid repair/order options')
        if type(search_flags) is not int or not 0 <= search_flags <= 3:
            raise ValueError('Invalid detailed-search flags (0..3)')
        if repair and not guided:
            raise ValueError('Coupled repair requires global guides')
        if backbone_only and guided:
            raise ValueError('Backbone routing is unguided')
        if priority_only and guided:
            raise ValueError('Power skeleton routing is unguided')
        options = RouteOptions(
            expansions,
            predicates,
            seconds,
            grid_nm,
            seed,
            via_cost_nm,
            repair_trials,
            repair_nets,
            NET_ORDERS[net_order],
            REPAIR_MODES[repair_mode],
            search_flags,
            0,
        )
        with self._lock:
            self._alive()
            pointer = None if cancel is None else cancel._acquire(self.lib)
            try:
                return json.loads(
                    checked(
                        self.lib,
                        self.lib.pcbdc_evaluate(
                            self._pointer,
                            options,
                            int(bool(fresh))
                            | (0 if cache else 2)
                            | (4 if guided else 0)
                            | (8 if repair else 0)
                            | (32 if priority_only else 0)
                            | (64 if backbone_only else 0),
                            pointer,
                        ),
                    )
                )
            finally:
                if cancel is not None:
                    cancel._release()

    # ---- Repair and cleanup ----

    def protect_checked_connectivity(
        self, connectivity: Mapping[str, Any], *, physical_digest: str, board_sha256: str
    ) -> Report:
        """Records the pad groups an outside check found connected; returns the engine's JSON report as a dict.

        connectivity is a connectivity report. It is bound to this exact state (physical_digest) and to the checked
        board file (board_sha256). Later repairs must keep these groups connected. Changes no copper.
        """
        groups = connectivity['groups']
        indices = []
        offsets = [0]
        seen = set()
        for group in groups:
            pads = group['pads']
            if not pads or any(type(p) is not int or not 0 <= p < self.pad_count or p in seen for p in pads):
                raise ValueError('Invalid checked terminal group')
            if len(set(pads)) != len(pads):
                raise ValueError('Repeated checked terminal')
            seen.update(pads)
            indices.extend(pads)
            offsets.append(len(indices))
        if not indices:
            raise ValueError('Empty checked partition')
        if any(len(v) != 64 or any(c not in '0123456789abcdef' for c in v) for v in (physical_digest, board_sha256)):
            raise ValueError('Invalid checked state identity')
        operation = self.lib.pcbdc_set_repair_contract
        pads = (C.c_uint32 * len(indices))(*indices)
        starts = (C.c_uint32 * len(offsets))(*offsets)
        with self._lock:
            self._alive()
            return json.loads(
                checked(
                    self.lib,
                    operation(
                        self._pointer,
                        pads,
                        len(indices),
                        starts,
                        len(groups),
                        physical_digest.encode(),
                        board_sha256.encode(),
                    ),
                )
            )

    def repair_links(
        self,
        pairs: Iterable[Sequence[int]],
        *,
        physical_digest: str,
        seconds: float = 2.0,
        expansions: int = 100000,
        predicates: int = 1000000,
        grid_nm: int = 100000,
        seed: int = 0,
        via_cost_nm: int = 2000000,
    ) -> Report:
        """Routes copper between the given pairs of same-net pads; returns the engine's JSON report as a dict.

        The pairs are the links a board check found open. physical_digest must be this state's, so feedback meant for
        another state is refused.
        """
        pairs = list(pairs)
        if (
            not pairs
            or len(pairs) > self.pad_count
            or any(len(p) != 2 or any(not isinstance(i, int) or not 0 <= i < self.pad_count for i in p) for p in pairs)
        ):
            raise ValueError('Invalid terminal-pair feedback')
        options = RouteOptions(expansions, predicates, seconds, grid_nm, seed, via_cost_nm)
        indices = (C.c_uint32 * (2 * len(pairs)))(*(i for p in pairs for i in p))
        with self._lock:
            self._alive()
            return json.loads(
                checked(
                    self.lib,
                    self.lib.pcbdc_repair_links(self._pointer, options, indices, len(pairs), physical_digest.encode()),
                )
            )

    def local_repair(
        self,
        a: int,
        b: int,
        *,
        physical_digest: str,
        seconds: float = 5,
        expansions: int = 2000000,
        predicates: int = 20000000,
        grid_nm: int = 100000,
        radius_nm: int = 2500000,
        ripup: bool = True,
    ) -> Report:
        """Joins pads `a` and `b` with copper inside radius_nm; returns the engine's JSON report as a dict.

        ripup=True may also reroute local blockers. All or nothing, and every existing connection survives.
        """
        if any(isinstance(p, bool) or not isinstance(p, int) or not 0 <= p < self.pad_count for p in (a, b)):
            raise ValueError('Invalid local repair endpoints')
        with self._lock:
            self._alive()
            options = RouteOptions(expansions, predicates, seconds, grid_nm, 0, 2000000)
            return json.loads(
                checked(
                    self.lib,
                    self.lib.pcbdc_local_repair(
                        self._pointer, options, a, b, radius_nm, int(ripup), physical_digest.encode()
                    ),
                )
            )

    def rip_nets(self, nets: Iterable[int]) -> Report:
        """Removes the routed copper of these nets; returns the engine's JSON report as a dict.

        Protected access copper stays. For rerouting the nets that an 'mst-evict' plan asked to evict.
        """
        nets = list(nets)
        if not nets or any(type(n) is not int or not 0 <= n < self.net_count for n in nets):
            raise ValueError('Invalid nets to rip')
        raw = (C.c_uint32 * len(nets))(*nets)
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_rip_nets(self._pointer, raw, len(nets))))

    def cleanup_copper(self, *, seconds: float = 1.0, final: bool = True) -> Report:
        """Removes unused generated copper, all or nothing; returns the engine's JSON report as a dict.

        Repeats until nothing more can go. final=False keeps the unfinished escapes of incomplete nets. Check the result
        independently (DRC and the requirements that passed before) before keeping it.
        """
        if isinstance(seconds, bool) or not 0 < seconds <= 30:
            raise ValueError('Invalid cleanup budget')
        if not isinstance(final, bool):
            raise ValueError('final must be boolean')
        with self._lock:
            self._alive()
            operation = self.lib.pcbdc_cleanup_copper_final if final else self.lib.pcbdc_cleanup_copper
            return json.loads(checked(self.lib, operation(self._pointer, seconds)))

    def polish_copper(self, *, seconds: float = 30.0) -> Report:
        """Straightens and widens tracks and stitches vias, all or nothing; returns the engine's JSON report as a dict.

        Needs an independent DRC afterwards.
        """
        if isinstance(seconds, bool) or not 0 < seconds <= 120:
            raise ValueError('Invalid polish budget')
        with self._lock:
            self._alive()
            operation = self.lib.pcbdc_polish_copper
            return json.loads(checked(self.lib, operation(self._pointer, seconds)))

    # ---- Queries and export ----

    def connectivity(self) -> Report:
        """Returns the engine's connectivity report as a dict: the groups of pads joined by copper and planes."""
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_connectivity(self._pointer)))

    def poses(self) -> C.Array[Pose]:
        """Returns every component's pose as a ctypes array of Pose, indexed by component (pcbdc_get_poses)."""
        with self._lock:
            self._alive()
            result = (Pose * self.component_count)()
            checked(self.lib, self.lib.pcbdc_get_poses(self._pointer, result, len(result)), status=True)
            return result

    def pads(self) -> C.Array[Point]:
        """Returns every pad's position as a ctypes array of Point, indexed by pad (pcbdc_get_pads)."""
        with self._lock:
            self._alive()
            result = (Point * self.pad_count)()
            checked(self.lib, self.lib.pcbdc_get_pads(self._pointer, result, len(result)), status=True)
            return result

    def pad_records(self) -> C.Array[PadRecord]:
        """Returns every pad's geometry, net, component and layers as a ctypes array of PadRecord."""
        with self._lock:
            self._alive()
            result = (PadRecord * self.pad_count)()
            checked(self.lib, self.lib.pcbdc_pad_records(self._pointer, result, len(result)), status=True)
            return result

    def query_pads(self, bounds: Sequence[int], layers: int = 0xFFFFFFFF) -> list[int]:
        """Returns the indices of pads whose copper may reach into the box bounds = (x1, y1, x2, y2), in nm.

        layers is a layer mask. A conservative first filter, not a clearance check.
        """
        if len(bounds) != 4 or any(not isinstance(v, int) or abs(v) > 10**12 for v in bounds):
            raise ValueError('Spatial bounds require four bounded integer coordinates')
        if not isinstance(layers, int) or not 0 < layers <= 0xFFFFFFFF:
            raise ValueError('Invalid layer mask')
        with self._lock:
            self._alive()
            output = (C.c_uint32 * max(1, self.pad_count))()
            count = self.lib.pcbdc_query_pads(self._pointer, layers, *bounds, output, len(output))
            if count < 0:
                raise NativeError(self.lib.pcbdc_last_error().decode())
            return list(output[:count])

    def copper(self) -> C.Array[Copper]:
        """Returns the routed copper, tracks and vias, as a ctypes array of Copper (pcbdc_get_copper)."""
        with self._lock:
            self._alive()
            count = self.lib.pcbdc_copper_count(self._pointer)
            if count < 0:
                raise NativeError(self.lib.pcbdc_last_error().decode())
            result = (Copper * count)()
            checked(self.lib, self.lib.pcbdc_get_copper(self._pointer, result, count), status=True)
            return result

    def copper_legality(
        self, records: Iterable[Mapping[str, Any]], *, ignore_routed_copper: bool = False, seconds: float = 30
    ) -> Report:
        """Read-only: tests each copper record on its own for legality; returns the engine's JSON report as a dict.

        A record is tested against the board, pads and (unless ignore_routed_copper) routed copper, not against the
        other records. 'results' holds one [legal, kind, object] per record. A legal record is not yet a connection.
        """
        records = list(records)
        if not records or len(records) > 200000 or type(ignore_routed_copper) is not bool or not 0 < seconds <= 60:
            raise ValueError('Invalid copper legality query')
        metal = (Copper * len(records))(*(Copper(**row) for row in records))
        with self._lock:
            self._alive()
            return json.loads(
                checked(
                    self.lib,
                    self.lib.pcbdc_copper_legality(
                        self._pointer, metal, len(records), int(ignore_routed_copper), seconds
                    ),
                )
            )

    def plane_islands(self, *, seconds: float = 20.0) -> Report:
        """Estimates the islands of each filled plane on a raster; returns the engine's JSON report as a dict.

        Also reports plane terminals left isolated. A quick check, not the KiCad fill.
        """
        if isinstance(seconds, bool) or not 0 < seconds <= 120:
            raise ValueError('Invalid plane raster budget')
        with self._lock:
            self._alive()
            return json.loads(checked(self.lib, self.lib.pcbdc_plane_islands(self._pointer, seconds)))


class Cancellation:
    """A one-shot stop request for Candidate.route(cancel=...).

    request() may come from another thread and does not wait for the candidate's lock; the route call then
    returns with the copper it has committed so far.
    """

    def __init__(self, *, native_library: Path | str | None = None) -> None:
        self.lib = library(native_library)
        self._lock = threading.RLock()
        self._active = 0
        self._pointer = checked(self.lib, self.lib.pcbdc_cancel_create())
        self._finalizer = weakref.finalize(self, self.lib.pcbdc_cancel_drop, self._pointer)

    def _acquire(self, lib):
        with self._lock:
            if not self._finalizer.alive:
                raise NativeError('Cancellation token is closed')
            if lib._name != self.lib._name:
                raise NativeError('Cancellation token belongs to another native library')
            self._active += 1
            return self._pointer

    def _release(self):
        with self._lock:
            self._active -= 1

    def request(self) -> None:
        """Asks the route call that uses this token to stop (pcbdc_cancel_request); returns None."""
        with self._lock:
            if not self._finalizer.alive:
                raise NativeError('Cancellation token is closed')
            self.lib.pcbdc_cancel_request(self._pointer)

    def close(self) -> None:
        """Frees the token; raises NativeError while a route call still uses it."""
        with self._lock:
            if self._active:
                raise NativeError('Cancellation token is in use')
            self._finalizer()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ---- Part 3: engine options ----


class EngineOptions:
    """Named settings and per-stage inputs of the engine (native/options.hpp), kept in `options` below.

    Names are lower case here and upper case in the engine: options.set(route_layer='F.Cu') sets ROUTE_LAYER.
    A value is text (numbers and booleans are converted, True is '1'); None unsets the option, which is not
    the same as an empty value.

        from pcbdc import engine
        engine.options.set(passive_levers=True, cluster_placement=True, cluster_gap_um=600)   # campaign settings
        with engine.options.scoped(route_layer='B.Cu', hard_width_floor_pct=80):             # one stage
            candidate.repair_links(...)

    Options are process-wide. A worker process does not inherit them: pass options.snapshot() to
    init_native_worker (the pool initializer) so each worker starts with the campaign's settings.
    Reports should record snapshot(), so a run can be repeated from its report alone.

    A process that runs several cases one after the other marks the campaign's settings once (mark()) and puts
    them back at the start of every case (reset()): what one case's stages set must not reach the next case,
    or a case's result depends on which case ran before it in the same process.
    """

    def __init__(self) -> None:
        self._values = {}  # NAME -> text, as last set from Python
        self._libraries = {}  # path -> loaded native library that has the option API
        self._mark = {}  # the campaign's settings, {lower-case name: text}, as of the last mark()

    def mark(self) -> None:
        """Remember the options set now as the campaign's settings, what reset() puts back."""
        self._mark = self.snapshot()

    def reset(self) -> None:
        """Make the options exactly those of the last mark() (none before any mark())."""
        self.restore(self._mark)

    def set(self, **options: OptionValue) -> None:
        """Set (or with None, unset) options in this process, for every loaded native library. A name the
        engine does not know is an error, at the latest when the library is loaded."""
        for key, value in options.items():
            name = key.upper()
            text = None if value is None else _option_text(value)
            for lib in self._libraries.values():
                _push_option(lib, name, text)
            if text is None:
                self._values.pop(name, None)
            else:
                self._values[name] = text

    def get(self, name: str, default: str | None = None) -> str | None:
        """The text last set for an option, or `default` while it is unset."""
        return self._values.get(name.upper(), default)

    def enabled(self, name: str) -> bool:
        """True for an option set to anything but '' or '0' (the engine's rule for switches)."""
        return self._values.get(name.upper(), '0') not in ('', '0')

    @contextmanager
    def scoped(self, **options: OptionValue) -> Iterator[None]:
        """Set options for the duration of a block and put back what was there before, also on an exception."""
        before = {key: self._values.get(key.upper()) for key in options}
        self.set(**options)
        try:
            yield
        finally:
            self.set(**before)

    def snapshot(self) -> dict:
        """The options set in this process, {lower-case name: text}: for reports and for worker processes."""
        return {name.lower(): value for name, value in sorted(self._values.items())}

    def restore(self, options: Mapping[str, OptionValue] | None) -> None:
        """Make the process's options exactly `options` (a snapshot)."""
        self.set(**{name.lower(): None for name in self._values if name.lower() not in (options or {})})
        self.set(**(options or {}))

    def known(self) -> list:
        """[{name, kind, text}] from the loaded native library, [] before one is loaded."""
        for lib in self._libraries.values():
            return json.loads(lib.pcbdc_options().decode())['known']
        return []

    def register(self, lib: C.CDLL) -> None:
        """Called when a native library is loaded: it receives every option set so far."""
        self._libraries[getattr(lib, '_name', id(lib))] = lib
        for name, value in self._values.items():
            _push_option(lib, name, value)

    def __reduce__(self) -> str:
        # Pickle by name: a method such as options.restore handed to another process acts on that process's store.
        return 'options'


options = EngineOptions()  # the process's one option store


def _option_text(value):
    if value is True:
        return '1'
    if value is False:
        return '0'
    if isinstance(value, (int, float, str)):
        return str(value)
    raise TypeError(f'Engine option values are text, numbers or booleans, not {type(value).__name__}')


def _push_option(lib, name, value):
    if lib.pcbdc_set_option(name.encode(), None if value is None else value.encode()) != 0:
        raise KeyError(f'Unknown engine option {name.lower()} (see engine.options.known())')


# ---- Part 4: database reuse in worker processes ----
#
# Opening a database and restoring a checkpoint cost far more than forking a candidate. A worker process that
# evaluates many trials on the same bundle calls init_native_worker once (as the pool initializer) and then
# uses open_database and fork_candidate, which reuse what the process already has open. Without
# init_native_worker the two functions simply open and close.

_pool = None  # this process's DatabasePool, set by init_native_worker


@contextmanager
def open_database(bundle: Path | str, *, native_library: Path | str | None = None) -> Iterator[Database]:
    """Context manager for the Database of `bundle`: the worker's cached one, or without a cache a new one that
    is closed on exit."""
    if _pool is not None:
        with _pool.open(bundle, native_library=native_library) as db:
            yield db
    else:
        with Database(bundle, native_library=native_library) as db:
            yield db


@contextmanager
def fork_candidate(db: Database, snapshot: Path | str | None = None) -> Iterator[Candidate]:
    """Context manager for a Candidate of `db` at the checkpoint `snapshot` (None: the initial state): in a
    worker a fork of the cached restored state, otherwise a new db.candidate(snapshot)."""
    if _pool is not None:
        with _pool.candidate(db, snapshot) as candidate:
            yield candidate
    else:
        with db.candidate(snapshot) as candidate:
            yield candidate


def init_native_worker(limit: int = 4, option_snapshot: Mapping[str, OptionValue] | None = None) -> None:
    """Pool initializer: gives this process a cache of up to `limit` open databases. option_snapshot: the
    parent's options.snapshot(); a spawned worker starts without any options."""
    global _pool
    if option_snapshot is not None:
        options.restore(option_snapshot)
    options.mark()  # each case of this worker starts from these settings (options.reset)
    if _pool is not None:
        _pool.close()
    _pool = DatabasePool(limit)
    atexit.register(_pool.close)


def worker_stats() -> Report:
    """The counters of this process's cache (see DatabasePool.stats), {} without one."""
    return _pool.stats() if _pool else {}


class DatabasePool:
    """Up to `limit` open databases, and as many restored checkpoints, kept open for reuse in one process.

    A database is found again by bundle path, manifest digest and library digest, and the bundle's files are
    hashed on every use, so changed files never reuse old geometry.
    """

    def __init__(self, limit: int = 4) -> None:
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError('Expected 1..32 cached databases')
        self.limit = limit
        self.entries = OrderedDict()
        self.hits = 0
        self.loads = 0
        self.active = {}
        self.seeds = OrderedDict()
        self.forks = 0

    @contextmanager
    def open(self, bundle: Path | str, *, native_library: Path | str | None = None) -> Iterator[Database]:
        """Context manager for the cached Database of `bundle`; opens it first if needed, closing the least
        recently used idle one when the cache is full."""
        path = Path(bundle).resolve()
        manifest = json.loads((path / 'bundle.json').read_text())
        # Validate bytes even on a cache hit; mutable paths never authorize stale geometry.
        for name, key in [('design.pcir', 'sha256'), ('design.json', 'json_sha256')]:
            if file_digest(path / name) != manifest[key]:
                raise ValueError('Compiled bundle changed: ' + name)
        library_path = (
            Path(native_library).resolve()
            if native_library
            else next((p for p in _built_libraries() if p.exists()), None)
        )
        if library_path is None:
            raise NativeError(NO_LIBRARY)
        key = (str(path), digest(manifest), file_digest(library_path))
        if key in self.entries:
            self.hits += 1
            db = self.entries.pop(key)
            self.entries[key] = db
        else:
            if len(self.entries) >= self.limit:
                unused = next((k for k in self.entries if not self.active.get(k)), None)
                if unused is not None:
                    old = self.entries.pop(unused)
                    self.close_seeds(old)
                    old.close()
            db = Database(path, native_library=library_path)
            self.loads += 1
            if len(self.entries) < self.limit:
                self.entries[key] = db
        self.active[key] = self.active.get(key, 0) + 1
        try:
            yield db
        finally:
            self.active[key] -= 1
            if not self.active[key]:
                del self.active[key]
            if key not in self.entries:
                db.close()

    @contextmanager
    def candidate(self, db: Database, snapshot: Path | str | None = None) -> Iterator[Candidate]:
        """Context manager for a fork of the cached Candidate restored from `snapshot`; without a snapshot, or
        for a database that is not cached, a plain db.candidate(snapshot)."""
        if snapshot is None or db not in self.entries.values():
            with db.candidate(snapshot) as child:
                yield child
            return
        key = (id(db), file_digest(snapshot))
        if key in self.seeds:
            base = self.seeds.pop(key)
            self.seeds[key] = base
        else:
            if len(self.seeds) >= self.limit:
                _, old = self.seeds.popitem(last=False)
                old.close()
            base = db.candidate(snapshot)
            self.seeds[key] = base
        self.forks += 1
        with base.fork() as child:
            yield child

    def close_seeds(self, db: Database) -> None:
        """Closes the cached restored candidates of `db`."""
        for key in list(self.seeds):
            if key[0] == id(db):
                self.seeds.pop(key).close()

    def close(self) -> None:
        """Closes every cached candidate and database."""
        for base in self.seeds.values():
            base.close()
        self.seeds.clear()
        for db in self.entries.values():
            db.close()
        self.entries.clear()

    def stats(self) -> dict[str, int]:
        """Counters for reports: databases opened, cache hits, databases held, candidates forked."""
        return dict(
            database_loads=self.loads,
            database_hits=self.hits,
            cached_databases=len(self.entries),
            candidate_forks=self.forks,
        )


# ---- Part 5: C structures and option codes ----
#
# These mirror the structs and enums of native/api.h field for field. library() compares their sizes with the
# loaded library's before anything else is called.


class Point(C.Structure):
    """pcbdc_point: a position on the board, in nm."""

    _fields_ = [('x', C.c_int64), ('y', C.c_int64)]


class Pose(C.Structure):
    """pcbdc_pose: where a component sits: origin in nm, rotation in millionths of a degree, board side."""

    _fields_ = [
        ('x', C.c_int64),
        ('y', C.c_int64),
        ('angle_udeg', C.c_int32),
        ('bottom', C.c_uint8),
        ('reserved', C.c_uint8 * 3),
    ]

    def dictionary(self) -> Report:
        """The pose as a plain dict: x, y, angle_udeg, bottom."""
        return dict(x=self.x, y=self.y, angle_udeg=self.angle_udeg, bottom=bool(self.bottom))


class PadRecord(C.Structure):
    """pcbdc_pad_record: one pad: position, size and drill in nm, net, component, layer mask, shape and kind."""

    _fields_ = [
        ('x', C.c_int64),
        ('y', C.c_int64),
        ('size_x', C.c_int64),
        ('size_y', C.c_int64),
        ('drill_x', C.c_int64),
        ('drill_y', C.c_int64),
        ('net', C.c_int32),
        ('component', C.c_uint32),
        ('layers', C.c_uint32),
        ('shape', C.c_uint8),
        ('kind', C.c_uint8),
        ('reserved', C.c_uint8 * 2),
    ]


class Copper(C.Structure):
    """pcbdc_copper: one piece of routed copper, a track segment or (with drill_nm) a via, in nm."""

    _fields_ = [
        ('x1', C.c_int64),
        ('y1', C.c_int64),
        ('x2', C.c_int64),
        ('y2', C.c_int64),
        ('width_nm', C.c_int64),
        ('drill_nm', C.c_int64),
        ('net', C.c_int32),
        ('layers', C.c_uint32),
    ]

    def dictionary(self) -> Report:
        """The record as a plain dict of its fields."""
        return {name: getattr(self, name) for name, _ in self._fields_}


class RouteOptions(C.Structure):
    """pcbdc_route_options: the budgets and switches of detailed routing; Candidate.route explains them."""

    _fields_ = [
        ('expansion_budget', C.c_uint64),
        ('predicate_budget', C.c_uint64),
        ('seconds', C.c_double),
        ('grid_nm', C.c_int64),
        ('seed', C.c_uint64),
        ('via_cost_nm', C.c_int64),
        ('repair_trials', C.c_uint32),
        ('repair_nets', C.c_uint32),
        ('net_order', C.c_uint32),
        ('repair_mode', C.c_uint32),
        ('search_flags', C.c_uint32),
        ('reserved', C.c_uint32),
    ]


class GlobalOptions(C.Structure):
    """pcbdc_global_options: the budgets of global planning; Candidate.global_plan explains them."""

    _fields_ = [
        ('grid_nm', C.c_int64),
        ('seconds', C.c_double),
        ('expansion_budget', C.c_uint64),
        ('seed', C.c_uint64),
        ('iterations', C.c_uint32),
        ('connection_expansions', C.c_uint32),
    ]


# Candidate.route(net_order=...): the order of nets with the same declared priority. hash: seeded hash;
# density: most foreign pads per mm^2 in the net's box first; short: smallest half-perimeter first.
NET_ORDERS = {'hash': 0, 'density': 1, 'short': 2}

# Candidate.route(repair_mode=...): which nets coupled repair may rip up. blockers: those recorded by failed
# searches; regional: all nets with copper near an unresolved pad; negotiated: regional, ranked by rip history.
REPAIR_MODES = {'blockers': 0, 'regional': 1, 'negotiated': 2}

# Candidate.route(search_flags=...): add the values. pending-slice: a larger work slice per connection, divided
# by the pads still pending; wide-goals: up to 128 copper targets per attachment instead of 32.
SEARCH_FLAGS = {'pending-slice': 1, 'wide-goals': 2}


# ---- Part 6: loading the library ----


NO_LIBRARY = 'The native library is not built: run `pcbdc build` before loading a design'


def library(path: Path | str | None = None) -> C.CDLL:
    """Loads the engine library, declares its C functions and checks that it fits this file; returns the ctypes
    library, which also carries library_sha256 and engine_fingerprint.

    path: a library file; by default the one cmake built. Raises NativeError when there is none, or when its
    ABI version, structure sizes or build metadata disagree with this file.
    """
    paths = [Path(path)] if path else _built_libraries()
    found = next((p for p in paths if p.is_file()), None)
    if found is None:
        raise NativeError(NO_LIBRARY)
    frozen, sha256 = _frozen_copy(found)
    lib = C.CDLL(str(frozen))
    lib.library_sha256 = sha256
    _declare(lib)
    if lib.pcbdc_abi_version() != 4:
        raise NativeError('Incompatible native ABI')
    sizes = (C.c_uint32 * 6)()
    if lib.pcbdc_abi_layout(sizes, len(sizes)) != 0 or list(sizes) != [
        C.sizeof(t) for t in (Point, Pose, PadRecord, Copper, RouteOptions, GlobalOptions)
    ]:
        raise NativeError('Python/C++ ABI structure layout mismatch')
    lib.engine_fingerprint = lib.pcbdc_build_fingerprint().decode()
    metadata = found.parent / 'build-info.json'
    if metadata.exists() and json.loads(metadata.read_text())['fingerprint'] != lib.engine_fingerprint:
        raise NativeError('Native library and build metadata disagree; finish rebuilding')
    options.register(lib)
    return lib


def checked(lib: C.CDLL, value: Any, *, status: bool = False) -> Any:
    """Returns `value`, the result of a native call, or raises the engine's last error if it means failure.

    Failure is NULL for calls that return a handle or a report, and with status=True anything but 0. The error
    is UnsupportedError when the engine's message starts 'unsupported: ', otherwise NativeError.
    """
    if (value != 0) if status else (not value):
        message = lib.pcbdc_last_error().decode('utf-8')
        if message.startswith('unsupported: '):
            raise UnsupportedError(message.removeprefix('unsupported: '))
        raise NativeError(message)
    return value


# A build directory shared between machines can hold another platform's library; only this one loads here.
LIBRARY_NAME = 'libpcbdc_native.dylib' if sys.platform == 'darwin' else 'libpcbdc_native.so'


def _built_libraries():
    """Where cmake puts the library for this platform: LIBRARY_NAME in the build directory."""
    return [build_root() / LIBRARY_NAME]


def _frozen_copy(found):
    """Copies the library file into the cache under its SHA-256; returns (path of the copy, the digest).

    dlopen caches by path name. Loading a copy named after the exact bytes means that rebuilding during a long
    Python session cannot silently keep using the old library at the build path.
    """
    raw = found.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    frozen = cache_root() / 'native' / sha256 / found.name
    frozen.parent.mkdir(parents=True, exist_ok=True)
    if not frozen.exists() or hashlib.sha256(frozen.read_bytes()).hexdigest() != sha256:
        fd, temporary = tempfile.mkstemp(dir=frozen.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, frozen)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return frozen, sha256


# ---- Part 7: the C function table ----
#
# One row per function of native/api.h: name: (result type, [argument types]). A result of _TEXT is the
# engine's JSON report (NULL on failure), _HANDLE a database, candidate or cancellation token (NULL on failure)
# and _INT a status (0 is success) or a count (negative on failure). Arrays are passed as a pointer followed by
# their length.

_HANDLE = C.c_void_p
_TEXT = C.c_char_p
_INT = C.c_int
_SIZE = C.c_size_t
_U32 = C.c_uint32
_U64 = C.c_uint64
_I64 = C.c_int64
_F64 = C.c_double
_U32S = C.POINTER(C.c_uint32)

_PLACE_JOINT = [
    _HANDLE,  # candidate
    _F64,  # seconds
    _U64,  # seed
    _U32,  # starts
    _U64,  # moves
    _HANDLE,  # boost pad pairs (uint32)
    _HANDLE,  # boost factors (double)
    _SIZE,  # number of boosts
    _U32,  # escape_scale_pct
    _HANDLE,  # halo components (uint32)
    _HANDLE,  # halo sizes in nm (int64)
    _SIZE,  # number of halos
    _U32,  # inflation_pct
    _F64,  # route_demand
    _F64,  # bin_density
    _F64,  # bin_target
]

# The C functions of the library and their types; a missing one is an error when the library loads.
FUNCTIONS = {
    # the library itself
    'pcbdc_abi_version': (_U32, []),
    'pcbdc_abi_layout': (_INT, [_U32S, _SIZE]),
    'pcbdc_build_fingerprint': (_TEXT, []),
    'pcbdc_last_error': (_TEXT, []),
    # databases, candidates, cancellation tokens
    'pcbdc_open': (_HANDLE, [_TEXT]),
    'pcbdc_close': (None, [_HANDLE]),
    'pcbdc_create': (_HANDLE, [_HANDLE]),
    'pcbdc_restore': (_HANDLE, [_HANDLE, _TEXT]),
    'pcbdc_fork': (_HANDLE, [_HANDLE]),
    'pcbdc_save': (_INT, [_HANDLE, _TEXT]),
    'pcbdc_drop': (None, [_HANDLE]),
    'pcbdc_cancel_create': (_HANDLE, []),
    'pcbdc_cancel_request': (None, [_HANDLE]),
    'pcbdc_cancel_drop': (None, [_HANDLE]),
    # state and reports
    'pcbdc_counts': (_INT, [_HANDLE, _U32S, _SIZE]),
    'pcbdc_report': (_TEXT, [_HANDLE]),
    'pcbdc_routing_report': (_TEXT, [_HANDLE]),
    'pcbdc_benchmark': (_TEXT, [_HANDLE, _U32]),
    # placement
    'pcbdc_set_pose': (_INT, [_HANDLE, _U32, Pose]),
    'pcbdc_place': (_TEXT, [_HANDLE, _F64, _U64]),
    'pcbdc_place_joint': (_TEXT, _PLACE_JOINT),
    'pcbdc_placement_report': (_TEXT, [_HANDLE]),
    'pcbdc_placement_clusters': (_TEXT, [_HANDLE]),
    'pcbdc_joint_report': (_TEXT, [_HANDLE, _U32, _U64]),
    # global plan and detailed routing
    'pcbdc_global_plan': (_TEXT, [_HANDLE, GlobalOptions, _TEXT]),
    'pcbdc_global_guides': (_TEXT, [_HANDLE]),
    'pcbdc_route': (_TEXT, [_HANDLE, RouteOptions]),
    'pcbdc_evaluate': (_TEXT, [_HANDLE, RouteOptions, _U32, _HANDLE]),
    'pcbdc_repair_links': (_TEXT, [_HANDLE, RouteOptions, _U32S, _SIZE, _TEXT]),
    # queries and export
    'pcbdc_connectivity': (_TEXT, [_HANDLE]),
    'pcbdc_get_poses': (_INT, [_HANDLE, C.POINTER(Pose), _SIZE]),
    'pcbdc_get_pads': (_INT, [_HANDLE, C.POINTER(Point), _SIZE]),
    'pcbdc_pad_records': (_INT, [_HANDLE, C.POINTER(PadRecord), _SIZE]),
    'pcbdc_query_pads': (_INT, [_HANDLE, _U32, _I64, _I64, _I64, _I64, _U32S, _SIZE]),
    'pcbdc_copper_count': (_INT, [_HANDLE]),
    'pcbdc_get_copper': (_INT, [_HANDLE, C.POINTER(Copper), _SIZE]),
    # engine options
    'pcbdc_set_option': (_INT, [_TEXT, _TEXT]),
    'pcbdc_options': (_TEXT, []),
    # placement with hard clearances and with frozen components
    'pcbdc_place_joint_clearance': (_TEXT, _PLACE_JOINT + [_HANDLE, _HANDLE, _SIZE]),
    'pcbdc_place_joint_frozen': (_TEXT, _PLACE_JOINT + [_HANDLE, _HANDLE, _SIZE, _HANDLE, _SIZE]),
    # package access
    'pcbdc_access_audit': (_TEXT, [_HANDLE, _F64]),
    'pcbdc_package_access_audit': (_TEXT, [_HANDLE, _F64]),
    'pcbdc_package_access_realize': (_TEXT, [_HANDLE, _F64]),
    'pcbdc_package_access_realize_transitions': (_TEXT, [_HANDLE, _F64]),
    'pcbdc_package_access_realize_conflicts': (_TEXT, [_HANDLE, _F64, _U32]),
    'pcbdc_package_access_realize_policy': (_TEXT, [_HANDLE, _F64, _U32, _U32]),
    'pcbdc_package_access_realize_scaled': (_TEXT, [_HANDLE, _F64, _U32, _U32, _F64]),
    'pcbdc_package_access_realize_pads': (_TEXT, [_HANDLE, _F64, _U32, _U32, _U32S, _SIZE]),
    'pcbdc_package_access_feedback': (_TEXT, [_HANDLE, _U32S, _SIZE, _F64, _U32]),
    'pcbdc_package_access_report': (_TEXT, [_HANDLE]),
    'pcbdc_access_conflict_graph': (_TEXT, [_HANDLE, C.POINTER(Copper), _U32S, _U32S, _SIZE, _F64]),
    'pcbdc_package_access_negotiate': (_TEXT, [_HANDLE, _U64, _U32, _U32, _F64]),
    'pcbdc_package_access_replace': (_TEXT, [_HANDLE, _TEXT, _F64]),
    'pcbdc_package_capture': (_TEXT, [_HANDLE, _U32S, _SIZE, _F64]),
    'pcbdc_package_capture_escapes': (_TEXT, [_HANDLE, _U32S, _SIZE, _F64]),
    'pcbdc_package_prepare': (_TEXT, [_HANDLE, _U64, _F64]),
    'pcbdc_package_prepare_targets': (_TEXT, [_HANDLE, _U64, _U32S, _SIZE, _F64]),
    'pcbdc_package_apply': (_TEXT, [_HANDLE, _TEXT, _F64]),
    'pcbdc_package_report': (_TEXT, [_HANDLE]),
    # global plan
    'pcbdc_global_plan_realize': (_TEXT, [_HANDLE, GlobalOptions, _TEXT]),
    'pcbdc_global_plan_evict': (_TEXT, [_HANDLE, GlobalOptions, _TEXT]),
    'pcbdc_coordinated_plan': (_TEXT, [_HANDLE, GlobalOptions, _TEXT]),
    'pcbdc_coordinated_replan': (_TEXT, [_HANDLE, GlobalOptions, _TEXT]),
    'pcbdc_negotiated_plan': (_TEXT, [_HANDLE, GlobalOptions, _TEXT, _U32]),
    'pcbdc_coordinated_plan_mode': (_TEXT, [_HANDLE, GlobalOptions, _TEXT, _U32, _U32, _U32]),
    'pcbdc_global_summary': (_TEXT, [_HANDLE]),
    # repair and cleanup
    'pcbdc_set_repair_contract': (_TEXT, [_HANDLE, _U32S, _SIZE, _U32S, _SIZE, _TEXT, _TEXT]),
    'pcbdc_local_repair': (_TEXT, [_HANDLE, RouteOptions, _U32, _U32, _I64, _U32, _TEXT]),
    'pcbdc_rip_nets': (_TEXT, [_HANDLE, _U32S, _SIZE]),
    'pcbdc_cleanup_copper': (_TEXT, [_HANDLE, _F64]),
    'pcbdc_cleanup_copper_final': (_TEXT, [_HANDLE, _F64]),
    'pcbdc_polish_copper': (_TEXT, [_HANDLE, _F64]),
    # queries
    'pcbdc_copper_legality': (_TEXT, [_HANDLE, C.POINTER(Copper), _SIZE, _U32, _F64]),
    'pcbdc_plane_islands': (_TEXT, [_HANDLE, _F64]),
}


def _declare(lib):
    """Gives each function of the loaded library its result and argument types from the tables above."""
    for name, (result, arguments) in FUNCTIONS.items():
        function = getattr(lib, name)
        function.argtypes = arguments
        function.restype = result
