# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Run a board from source to a checked, routed KiCad board: compile, place, route, repair, polish and check,
seed by seed, as a named recipe of settings says.

    pcbdc run pogo --seeds 1 2 3 4                 # the default recipe, 'small'
    pcbdc run core --seeds 1 2 --recipe dense --finish-seconds 180
    pcbdc place core --seeds 1 2 --recipe dense --render   # placement only

A run compiles each board once, then runs every (board, seed) case in its own worker: the bundle passes
(free modules, pin swaps) build the netlist the case routes, the stages of `stages()` below take it from an
empty board to a checked result, and feedback rounds may repeat the stages with placement hints from the
checked result. Each stage takes the case's `Case` and its docstring says what it needs and what it leaves.

A `Recipe` is one value for every option of a run. The table of options is the `Recipe` dataclass itself:
each field has its type, its default and a one-line meaning, and the command-line flags are generated from
it. Built-in recipes are 'small' (the default) and 'dense'; a project adds its own in pcbdc.toml:

    [recipe.tight]
    extends = "dense"
    finish_seconds = 300

Names a reader needs: `stages()`, `Case`, `Recipe`, `load_recipe`, `run_boards`, `place_boards`, `main`.

Parts
  1. The stage table and the Case
  2. The stages, in table order
  3. Loops around the stages: bundle passes and feedback rounds
  4. Recipes: the option table, built-in recipes, recipes from pcbdc.toml
  5. The run: engine settings, work budgets, compile, workers, run report
  6. Placement only
  7. Command line
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import multiprocessing
import os
import re
import sys
import time
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc import engine, lowering
from pcbdc.artifacts import ENV as ARTIFACT_ENV
from pcbdc.artifacts import LEVELS as ARTIFACT_LEVELS
from pcbdc.artifacts import dedupe_bundles, keeps_sources, prune_seed, should_prune, source_inventory, source_path
from pcbdc.project import file_digest, machine_profile
from pcbdc.power_audit import branch_current_table, trunk_minimum_table
from pcbdc.compiler import copy_trial_file, write_bundle
from pcbdc.engine import init_native_worker, open_database
from pcbdc.ffc import entries
from pcbdc.intent import layout_readiness
from pcbdc.project import ENGINE_ROOT, Project, build_root
from pcbdc.stages import (
    MetricCollector,
    case_timing,
    checked_links_iteration,
    guided_iteration,
    package_campaign,
    publish_png_sequence,
    record_stage,
    review_iteration,
    save,
    status_line,
    summary_lines,
    use_color,
    timing_text,
)

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.compiler import Design
    from pcbdc.engine import Candidate, Database

# ---- Part 1: the stage table and the Case ----


def stages() -> list[tuple[Callable[[Case], None], Callable[[Case], Any]]]:
    """The stages of one pass of a (board, seed) case, in order, as (stage, applies). A stage runs when
    applies(case) is true; the stages a recipe switches off are skipped. Each stage is in Part 2."""
    return [
        (try_placement_seeds, has_placement_trials),  # K placement sub-seeds; keep the cheapest trial plan
        (open_board, always),  # the case's own database and candidate
        (place, always),  # joint (or simple) placement; declared placement-trial scopes
        (lay_cells, placed_legally),  # cell slot report; the cells' declared copper
        (correct_pin_locality, corrects_pin_locality),  # small legal moves toward unmet pin-locality targets
        (refine_rail_placement, refines_rails),  # rotations and small shifts the rail plan finds cheaper
        (review_placement, always),  # checked placement; the case fails here when it is not legal
        (check_cable_entry, lambda case: case.recipe.ffc_entry),  # every cable connector faces a board edge
        (route_links, lambda case: case.recipe.local_connections or bool(case.links)),  # declared links first
        (route_critical_nets, routes_critical_nets),  # pairs and reference-plane nets on the bare board
        (fan_out, fans_out),  # escapes of fine-pitch packages, decided by trial plans
        (reserve_access, lambda case: case.recipe.router == 'guided'),  # package access before a guided plan
        (route_power_skeleton, lambda case: case.recipe.power_skeleton),  # power nets as their own stage
        (route_and_repair, always),  # probe and finish: plan, realize, repair, clean up, polish, clean up
        (route_pair_ends, lambda case: bool(case.split_pairs) and not case.recipe.critical_first),
        (review_with_kicad, lambda case: case.recipe.kicad_check == 'final'),  # one KiCad DRC of the result
        (repair_checked_links, lambda case: case.recipe.checked_links),  # repair KiCad-checked opens
        (publish, always),  # final board files, measurements, status
        (measure_support_paths, lambda case: case.support_pairs),  # datasheet needs: the copper to their parts
        (simulate_layout, lambda case: case.recipe.layout_sim),  # the declared analyses on the routed board
    ]


def always(case: Case) -> bool:
    return True


def has_placement_trials(case: Case) -> bool:
    return case.recipe.placement_trials > 1 and case.recipe.joint_placement and not case.round


def placed_legally(case: Case) -> bool:
    return (case.placed or {}).get('status') == 'native-legalized'


def corrects_pin_locality(case: Case) -> bool:
    return placed_legally(case) and (case.recipe.local_connections or case.recipe.pin_locality)


def refines_rails(case: Case) -> bool:
    return rail_settings(case.recipe)['refine'] and placed_legally(case)


def routes_critical_nets(case: Case) -> bool:
    return case.recipe.critical_first and bool(case.split_pairs or case.critical_singles)


def fans_out(case: Case) -> bool:
    return case.recipe.router == 'negotiated' and (case.recipe.fanout_first != 'off' or bool(case.declared_fanout))


def stage_plan(recipe: Recipe, design: Design) -> list:
    """Names of the stages one pass of `design` would run under `recipe` on a legally placed board."""
    case = Case(recipe, {}, None, Path('.'), design['name'], 1, Path('.'))
    case.derive(design)
    case.placed = dict(status='native-legalized')
    return [stage.__name__ for stage, applies in stages() if applies(case)]


@dataclass(eq=False)
class Case:
    """One pass of one (board, seed) through the stages: its inputs, what the stages share, and `report`, the
    case report that becomes case.json.

    The stages keep two checked rows (review_iteration results): `row`, the latest one, and `retained`, the
    accepted state the next routing step starts from."""

    recipe: Recipe
    policy: dict  # work budgets of the stages (run_policy)
    library: Path | None  # the run's copy of the native library
    output: Path  # run directory
    board: str
    seed: int
    bundle: Path  # the compiled board this pass routes
    round: int = 0  # feedback round; 0 is the first pass
    boosts: list = field(default_factory=list)  # placement pulls from power feedback
    halos: list = field(default_factory=list)  # placement halos: declared ones merged with feedback halos
    report: dict = field(default_factory=dict)
    # derived from the design before the first stage (derive)
    directory: Path | None = None
    route_seed: int = 0
    plan_grid_nm: int = 100_000
    split_pairs: list = field(default_factory=list)  # [(a, b, width_nm, gap_nm)] routed as fat traces
    pair_limits: dict = field(default_factory=dict)
    critical_singles: list = field(default_factory=list)
    all_pairs: str = ''  # the pairs engine option
    links: list = field(default_factory=list)  # declared links (Board.link)
    sequence_offset: int = 0  # 1 when a link stage adds a checked state before the routing stages
    hard_halos: list = field(default_factory=list)
    declared_fanout: set = field(default_factory=set)  # parts a fanout-first layout strategy names
    support_pairs: bool = False  # datasheet needs paired with their parts (circuit.support.bind)
    # set by the stages
    stack: ExitStack | None = None
    db: Database | None = None
    candidate: Candidate | None = None
    collector: MetricCollector | None = None
    place_seed: int = 0
    placed: dict | None = None
    placement_started: float = 0.0
    row: dict | None = None
    retained: dict | None = None

    def derive(self, design: Design) -> None:
        """Fill the fields that follow from the design and the recipe."""
        recipe = self.recipe
        self.split_pairs, self.pair_limits, self.critical_singles = lowering.pair_plan(
            design, pairs=recipe.pairs, critical_first=recipe.critical_first
        )
        self.all_pairs = ';'.join(f'{a}|{b}|{w}|{g}' for a, b, w, g in self.split_pairs)
        self.links = [] if recipe.local_connections else json.loads(design['intent_json']).get('links', [])
        self.sequence_offset = int(recipe.local_connections or bool(self.links))
        self.plan_grid_nm = lowering.plan_grid_nm(recipe.global_grid_um, design)
        self.declared_fanout = {i for s in lowering.layout_strategies(design, 'fanout-first') for i in s['components']}
        self.support_pairs = any(i.get('bound') for i in json.loads(design['intent_json']).get('circuit_support', ()))

    def record(
        self,
        candidate: Candidate,
        directory: Path,
        sequence: int,
        stage: str,
        *,
        previous: Report | None = None,
        operation: Report | None = None,
        final: bool = False,
    ) -> Report:
        """Check and record a stage state (stages.record_stage) at the recipe's artifact level and checker."""
        return record_stage(
            candidate,
            directory,
            sequence,
            stage,
            previous=previous,
            operation=operation,
            artifacts='full' if final or self.recipe.artifacts == 'all' else 'check-only',
            checker='native' if self.recipe.kicad_check == 'final' else 'kicad',
        )

    def protect(self, row: Mapping[str, Any]) -> None:
        """Hold a KiCad-checked state's connectivity as the contract later routing must keep."""
        if row['check'].get('board_sha256'):
            self.candidate.protect_checked_connectivity(
                row['check']['connectivity'],
                physical_digest=row['physical_digest'],
                board_sha256=row['check']['board_sha256'],
            )


def run_case(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    output: Path,
    board: str,
    seed: int,
    *,
    boosts: Iterable[Sequence[Any]] = (),
    round_: int = 0,
    halos: Iterable[Any] = (),
    bundle: Path | None = None,
) -> Report:
    """One pass of one (board, seed) through the stages; returns the case report (also saved as case.json).
    A stage that raises ends the pass with status 'operation-failed' and its error in the report."""
    case = start_case(recipe, library, policy, output, board, seed, boosts=boosts, round_=round_, halos=halos,
                      bundle=bundle)  # fmt: skip
    started, report = time.perf_counter(), case.report
    # The process's engine options as this pass starts: worker processes are reused across cases, so a summary
    # can show an option one case left for the next (pcbdc.diagnose couplings).
    report['engine_options'] = engine.options.snapshot()
    try:
        with ExitStack() as case.stack:
            for stage, applies in stages():
                if applies(case):
                    stage(case)
    except Exception as error:
        report['status'] = 'operation-failed'
        report['error'] = dict(type=type(error).__name__, message=str(error))
    if should_prune(report, recipe.artifacts):
        try:
            report['artifact_pruning'] = prune_seed(case.directory, report)
        except Exception as error:
            report['artifact_pruning_error'] = dict(type=type(error).__name__, message=str(error))
    report['steering_metrics'] = case.collector.values if case.collector else {}
    report['case_wall_s'] = time.perf_counter() - started
    report['timing'] = case_timing(report)
    print(f'seed {seed} pass {round_}: ' + timing_text(report['timing']), flush=True)
    save(case.directory / 'case.json', report)
    return report


def start_case(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    output: Path,
    board: str,
    seed: int,
    *,
    boosts: Iterable[Sequence[Any]],
    round_: int,
    halos: Iterable[Any],
    bundle: Path | None,
) -> Case:
    """The Case of one pass: the design's pairs, links and halos, its engine options (routing and placement
    options of the design, the layout profile), its directory and the initial case report."""
    bundle = Path(bundle) if bundle else output / 'bundles' / board
    design = json.loads((bundle / 'design.json').read_text())
    case = Case(recipe, policy, library, output, board, seed, bundle, round_, list(boosts))
    case.halos = lowering.declared_halos(bundle, halos)
    case.route_seed = case.place_seed = seed
    case.derive(design)
    power_vias = lowering.net_vias(design)
    engine.options.set(
        **lowering.routing_options(design, pairs=case.split_pairs, defer_partners=not recipe.critical_first)
    )  # via sizes per net, pairs, and the layer preferences and guarded areas the compiler derived
    case.hard_halos = lowering.hard_clearances(recipe, bundle)
    rails, light, corridors = rail_settings(recipe), None, None
    if rails['light'] and 'rail_light_pads' not in recipe.engine_options:
        # From the design this case routes: pin swaps and free modules rebuild the netlist, so pad indices
        # can differ from the run's first bundle.
        light = lowering.light_pads(design)
        engine.options.set(rail_light_pads=','.join(str(row['pad']) for row in light) or None)
    if rails['corridors']:
        corridors = lowering.corridor_halos(design, [row['pad'] for row in light or ()])
        merged = dict(case.halos)
        for i, nm in corridors:
            merged[i] = max(merged.get(i, 0), nm)
        case.halos = sorted(merged.items())
    layout_profile = case_layout_profile(recipe, design, output, board, seed)
    case.directory = output / board / f'seed-{seed}' / (f'round-{round_}' if round_ else '')
    case.directory.mkdir(parents=True)
    case.report = dict(
        board=board,
        seed=seed,
        route_seed=seed,
        round=round_,
        power_vias=[list(v) for v in power_vias],
        boosts=list(boosts),
        halos=[list(h) for h in case.halos],
        hard_halos=[list(h) for h in case.hard_halos],
        bundle=str(bundle),
        iterations=[],
        layout_profile=layout_profile,
        input_state=None,
        cache='new database and empty per-stage resource directories',
        status='in-progress',
    )
    if light is not None:
        case.report['rail_light_pads'] = light  # pad, reference, pin, net and why, for a person to read
    if corridors is not None:
        refs = [c['reference'] for c in design['components']]
        case.report['rail_corridors'] = {refs[i]: nm for i, nm in corridors}  # halos merged into 'halos'
    engine.options.set(**lowering.placement_options(bundle))
    return case


def case_layout_profile(recipe: Recipe, design: Design, output: Path, board: str, seed: int) -> Report | None:
    """The layout profile of a case: the recipe's profile, then the board's own layout() settings, then the
    recipe's pretty value; written to profiles/<board>-seed-<seed>.json and handed to the engine. None (and
    the run's own profile option) when none of the three is given."""
    board_layout = json.loads(design.get('intent_json', '{}')).get('layout') or {}
    base = recipe.layout_profile
    if not (base or board_layout or recipe.pretty is not None):
        engine.options.set(layout_profile=base)
        return None
    profile = json.loads(Path(base).read_text()) if base else {}
    profile.update(board_layout)
    if recipe.pretty is not None:
        profile['pretty'] = recipe.pretty
    profile.setdefault('name', Path(base).stem if base else 'board')
    path = output / 'profiles' / f'{board}-seed-{seed}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, indent=2) + '\n')
    engine.options.set(layout_profile=str(path))
    return profile


# ---- Part 2: the stages, in table order ----


def try_placement_seeds(case: Case) -> None:
    """Needs the bundle. Places with placement_trials sub-seeds, a quick trial plan on each; leaves the
    cheapest sub-seed as case.place_seed and the trial rows in the report."""
    best, rows = lowering.place_with_trials(
        case.recipe, case.library, case.policy, case.bundle, case.seed, case.directory / 'place-trials',
        case.recipe.placement_trials,
    )  # fmt: skip
    case.place_seed = best['place_seed']
    case.report['placement_trials'] = dict(
        chosen=best['trial'], rows=[{k: v for k, v in r.items() if k != 'poses'} for r in rows]
    )


def open_board(case: Case) -> None:
    """Needs the bundle. Opens a new database (only this case's own checked states can be retained) and its
    candidate; leaves case.db, case.candidate and the metric collector."""
    case.db = case.stack.enter_context(open_database(case.bundle, native_library=case.library))
    case.candidate = case.stack.enter_context(case.db.candidate())
    case.collector = MetricCollector(case.db.design)


def place(case: Case) -> None:
    """Needs the open candidate. Joint placement with the recipe's placer settings (or the simple placer),
    then the placement-trial scopes the board declares (first pass only); leaves case.placed."""
    recipe, c = case.recipe, case.candidate
    case.placement_started = time.perf_counter()
    if recipe.joint_placement:
        case.placed = lowering.place_joint(
            c, recipe, seed=case.place_seed, halos=case.halos, hard_halos=case.hard_halos, boosts=case.boosts
        )
    else:
        case.placed = c.place(seconds=30, seed=case.seed)
    declared = lowering.layout_strategies(case.db.design, 'placement-trials')
    # A feedback round changes the placement by its halos or boosts and is itself one more trial.
    if declared and recipe.joint_placement and placed_legally(case) and not case.round:
        case.report['scoped_placement_trials'] = lowering.scoped_placement_trials(case, declared)


def lay_cells(case: Case) -> None:
    """Needs a legal placement. Reports cell members off their slot and lays the cells' declared copper on the
    bare placement, where it stays."""
    c, design = case.candidate, case.db.design
    case.report['cell_slots_off'] = lowering.cell_slots(design, c.poses())
    if case.report['cell_slots_off']:
        print(f'seed {case.seed} cell members off their slot: {case.report["cell_slots_off"]}', flush=True)
    laid = lowering.lay_cell_copper(c, design, seed=case.route_seed)
    if laid:
        case.report['cell_copper'] = laid


def correct_pin_locality(case: Case) -> None:
    """Needs a legal placement. Bounded legal moves toward unmet pin-locality targets (not with hard
    clearances); the result is recorded in the placement report."""
    from pcbdc.intent import localize_pins

    case.placed['pin_locality_correction'] = (
        localize_pins(case.candidate) if not case.hard_halos else dict(status='skipped-hard-clearance-experiment')
    )


def refine_rail_placement(case: Case) -> None:
    """Needs the final legal placement (cells laid, pin locality corrected), before anything is routed. Tries
    other rotations and small shifts of the parts on power nets and keeps those that make the finish's own
    plan cheaper (lowering.refine_rails); the report goes into the placement report."""
    recipe = case.recipe
    report = lowering.refine_rails(case, plans=recipe.rail_refine_plans, seconds=recipe.rail_refine_seconds,
                                   orders=recipe.rail_refine_orders)  # fmt: skip
    case.placed['rail_refinement'] = report
    moves = ', '.join(f'{m["reference"]} {m["move"]}' for m in report['accepted']) or 'none'
    print(f'seed {case.seed} rail refinement: {report["plans"]} plans, {report["seconds"]} s, '
          f'score {report["score_before"]} -> {report["score_after"]}, moves: {moves}'
          + (' (stopped by the clock: depends on machine load)' if report['stopped'] == 'seconds' else ''),
          flush=True)  # fmt: skip


def review_placement(case: Case) -> None:
    """Needs the placement. Checks it (the first checked row, also the first retained one); raises when the
    placement is not legal or not accepted."""
    c, report = case.candidate, case.report
    report['placement_s'] = time.perf_counter() - case.placement_started
    report['placement'] = case.placed
    case.collector.placement(c, case.placed)
    if placed_legally(case):
        c.route(seconds=1, predicates=1, seed=case.route_seed)  # the audited empty contact state
    row = case.record(c, case.directory / 'placement', 0, 'fresh-source-placement',
                      operation=dict(placement=case.placed), final=True)  # fmt: skip
    report['iterations'].append(row)
    if not placed_legally(case) or not row['accepted']:
        raise ValueError('Fresh source placement failed independent acceptance')
    case.row = case.retained = row
    case.protect(row)


def check_cable_entry(case: Case) -> None:
    """Needs the placement. Raises unless every cable connector of the audited family (pcbdc.ffc) opens
    toward a board edge."""
    if not all(item['edge_entry'] for item in entries(case.candidate)):
        raise ValueError('Fresh source FFC entry failed')


def route_links(case: Case) -> None:
    """Needs the checked placement. Lays declared links and local connections (lowering.lay_declared_links);
    raises when the result is not accepted."""
    case.row = case.retained = lowering.lay_declared_links(case)
    case.protect(case.row)


def route_critical_nets(case: Case) -> None:
    """Needs the checked state after links. Routes pairs and critical single nets on the bare board
    (lowering.lay_critical_nets); records copper groups per critical net; raises when not accepted."""
    t = time.perf_counter()
    report = case.report
    report['critical'] = lowering.lay_critical_nets(case)
    report['critical_s'] = time.perf_counter() - t
    row = case.record(case.candidate, case.directory / 'critical', 1, 'critical-nets', previous=case.row,
                      operation=dict(critical=report['critical']), final=True)  # fmt: skip
    report['iterations'].append(row)
    counts = {}
    for g in row['check'].get('connectivity', {}).get('groups', []):
        counts[g['net']] = counts.get(g['net'], 0) + 1
    staged = [n for a, b, _, _ in case.split_pairs for n in (a, b)] + case.critical_singles
    names = [n['name'] for n in case.db.design['nets']]
    report['critical_groups'] = {names[n]: k for n, k in counts.items() if names[n] in staged}
    if not row['accepted']:
        raise ValueError('Critical-net stage failed independent acceptance')
    case.row = case.retained = row
    case.protect(row)


def fan_out(case: Case) -> None:
    """Needs the latest checked state. Lays the escapes of fine-pitch packages before the plan: small parts
    always, larger ones as the fanout trial decides (lowering.fanout_trial); an accepted result is retained."""
    recipe, c, row = case.recipe, case.candidate, case.row
    small, large = lowering.fanout_pads(case.db.design, recipe.fanout_first)
    pads, trial = list(small), None
    if large and recipe.fanout_first == 'auto' and not row['check'].get('board_sha256'):
        trial, kept = lowering.fanout_trial(case, small, large)
        pads = small + kept
    elif large and recipe.fanout_first == 'fine-pitch':
        pads = small + large
    case.report['fanout_trial'] = trial
    if not pads:
        return
    t = time.perf_counter()
    if not row['check'].get('board_sha256'):
        # The package transaction needs the source terminal partition: the exact native audit, tagged with the
        # physical digest instead of a KiCad board hash.
        c.protect_checked_connectivity(
            row['check']['connectivity'], physical_digest=row['physical_digest'], board_sha256=row['physical_digest']
        )
    fanout = c.package_access_realize(
        seconds=30, pads=pads, diagnostics='summary', plane_taps_first=recipe.plane_taps_first
    )
    operation = dict(
        fanout=dict(
            pads=len(pads),
            state=fanout.get('state'),
            uncovered=(fanout.get('diagnosis') or {}).get('uncovered'),
            trial=trial,
        ),
        call_s=time.perf_counter() - t,
    )
    case.row = case.record(c, case.directory / 'fanout', 1 + case.sequence_offset, 'fine-pitch-fanout',
                           previous=row, operation=operation)  # fmt: skip
    case.report['iterations'].append(case.row)
    if case.row['accepted']:
        case.retained = case.row


def reserve_access(case: Case) -> None:
    """Guided router only. Needs the checked placement. An access-context plan and its views, then package
    access reservations for every terminal; raises when they are not accepted."""
    recipe, c, report, directory = case.recipe, case.candidate, case.report, case.directory
    planner_views = recipe.artifacts in ('planner', 'all')
    t = time.perf_counter()
    plan = c.global_plan(**case.policy['global'], planner=recipe.planner, seed=case.route_seed,
                         diagnostics='full' if planner_views else 'final',
                         cache_directory=directory / 'access-context-resources')  # fmt: skip
    report['access_context_global_s'] = time.perf_counter() - t
    case.collector.global_plan(plan)
    guides = c.global_guides()
    t = time.perf_counter()
    views = lowering.access_context_artifacts(c, guides, directory / 'access-context', all_iterations=planner_views)
    report['access_context'] = dict(report=plan, artifacts=views)
    report['access_context_artifacts_s'] = time.perf_counter() - t
    status_line('guided', dict(accepted=False))
    t = time.perf_counter()
    details = recipe.artifacts == 'all' or recipe.access_diagnostics == 'full'
    options = dict(
        seconds=60,
        fanout_distance_multiplier=recipe.fanout_distance_multiplier,
        trial_transition_banks=recipe.trial_transition_banks,
        trial_conflict_nodes=recipe.trial_conflict_nodes,
        plane_taps_first=recipe.plane_taps_first,
        diagnostics='full' if details else 'summary',
    )
    access = c.package_access_realize(**options)
    case.collector.access(access)
    report['access_s'] = time.perf_counter() - t
    report['access_options'] = options
    # Counts, reasons and selected ids by default; full alternative geometry only when asked for.
    t = time.perf_counter()
    path = directory / ('access-operation.json.gz' if details else 'access-operation.json')
    if details:
        import gzip

        with gzip.open(path, 'wt', encoding='utf-8') as stream:
            json.dump(access, stream, separators=(',', ':'), allow_nan=False)
    else:
        save(path, access)
    report['access_artifacts_s'] = time.perf_counter() - t
    summary = dict(
        state=access['state'],
        conflict_search=access['diagnosis'].get('conflict_search'),
        canonical_operation=str(path),
        operation_sha256=file_digest(path),
    )
    row = case.record(c, directory / 'access', 1 + case.sequence_offset, 'fresh-source-access-reservations',
                      previous=case.row, operation=dict(access=summary, call_s=report['access_s']))  # fmt: skip
    report['iterations'].append(row)
    if not row['accepted']:
        raise ValueError('Fresh source access failed independent acceptance')
    case.row = case.retained = row


def route_power_skeleton(case: Case) -> None:
    """Needs the retained state. Routes only the declared-priority (power) nets, unguided and checked, before
    the signals compete for room; an accepted result is retained."""
    with case.db.candidate(case.retained['checkpoint']) as trial:
        t = time.perf_counter()
        # Bounded by operations (20M expansions); 120 s is only the overload fallback.
        routed = trial.route(seconds=120, expansions=20_000_000, predicates=400_000_000, grid_nm=100_000,
                             seed=case.route_seed, via_cost_nm=6_000_000, priority_only=True)  # fmt: skip
        operation = dict(
            route=dict(status=routed.get('status'), termination=routed.get('termination')),
            call_s=time.perf_counter() - t,
        )
        row = case.record(trial, case.directory / 'power', 2 + case.sequence_offset, 'fresh-source-power-skeleton',
                          previous=case.retained, operation=operation)  # fmt: skip
        case.report['iterations'].append(row)
        if row['accepted']:
            case.retained = row


def route_and_repair(case: Case) -> None:
    """Needs the retained state. The probe (a small-budget pass, unless the recipe skips it) and the finish:
    each a negotiated plan realized as copper, repair rounds, cleanup and polish (stages.guided_iteration),
    each from the retained state, an accepted result retained. Raises when hard power widths are asked for
    and a trunk could not be planned at its width."""
    recipe, report, db = case.recipe, case.report, case.db
    passes = ((3, 'probe'), (4, 'finish')) if recipe.power_skeleton else ((2, 'probe'), (3, 'finish'))
    if not recipe.probe:
        passes = passes[1:]
    negotiated = recipe.router == 'negotiated'
    for sequence, stage in passes:
        with db.candidate(case.retained['checkpoint']) as trial:
            row = guided_iteration(
                trial,
                case.directory / stage,
                sequence + case.sequence_offset,
                case.retained,
                dict(case.policy, finish=case.policy[stage]),
                case.route_seed,
                stage='fresh-source-' + stage,
                negotiated=recipe.planner == 'negotiated',
                access_feedback=recipe.access_feedback and not negotiated,
                promote_feedback=stage == 'finish',
                planner='mst-realize' if negotiated else None,
                grid_nm=case.plan_grid_nm if negotiated else 200000,
                artifacts='check-only'
                if negotiated
                else ('full' if stage == 'finish' or recipe.artifacts == 'all' else 'check-only'),
                all_diagnostics=recipe.artifacts in ('planner', 'all'),
                checker='native' if recipe.kicad_check == 'final' else 'kicad',
            )
            row['published_pngs'] = publish_png_sequence(row, case.directory / 'png')
            save(Path(row['checkpoint']).with_suffix('.iteration.json'), row)
            report['iterations'].append(row)
            status_line('guided', row)
            if row.get('operation', {}).get('error') or row.get('error'):
                error = row.get('error', row.get('operation', {}).get('error'))
                report.setdefault('stage_failures', []).append(
                    dict(board=case.board, seed=case.seed, stage=stage, error=error)
                )
            if row['accepted']:
                case.retained = row
            plan = row.get('operation', {}).get('global_report') or {}
            unplanned = [db.design['nets'][n]['name'] for n in plan.get('trunk_unplanned_nets') or []]
            if recipe.hard_power_width and unplanned:
                report['power_width_failure'] = dict(stage=stage, nets=unplanned)
                raise ValueError('Hard power width: no plan at preferred width for ' + ', '.join(unplanned))


def route_pair_ends(case: Case) -> None:
    """Pairs routed with the finish (not critical-first). Needs the retained state: the held-back partner nets
    now have their split track; routes only their pads to it."""
    engine.options.set(pair_defer='')
    # Only the partners: other leftover opens exhausted the pass first.
    engine.options.set(route_only=','.join(b for _, b, _, _ in case.split_pairs))
    with case.db.candidate(case.retained['checkpoint']) as trial:
        t = time.perf_counter()
        try:
            routed = trial.route(seconds=60, expansions=4_000_000, predicates=80_000_000, grid_nm=100_000,
                                 seed=case.route_seed)  # fmt: skip
        finally:
            engine.options.set(route_only='')
        operation = dict(
            route=dict(status=routed.get('status'), termination=routed.get('termination')),
            pairs=[list(p) for p in case.split_pairs],
            call_s=time.perf_counter() - t,
        )
        if case.recipe.copper_cleanup == 'boundaries':
            operation['cleanup'] = trial.cleanup_copper()  # held off after the polish that laid the partners' tracks
        row = case.record(trial, case.directory / 'pairs', 6 + case.sequence_offset, 'pair-ends',
                          previous=case.retained, operation=operation)  # fmt: skip
        case.report['iterations'].append(row)
        if row['accepted']:
            case.retained = row


def review_with_kicad(case: Case) -> None:
    """Needs the retained native-checked state. One independent KiCad review before any repair or
    publication; raises when it is not accepted, else it is the retained state."""
    retained = case.retained
    with case.db.candidate(retained['checkpoint']) as final:
        t = time.perf_counter()
        row = review_iteration(final, case.directory / 'final', retained['sequence'] + 40, 'final-kicad',
                               previous=None, artifacts='full')  # fmt: skip
        row['native_estimate'] = retained['check'].get('missing_connection_records')
        row['kicad_review_s'] = time.perf_counter() - t
        case.report['iterations'].append(row)
        if not row['accepted']:
            raise ValueError(
                'Final KiCad review failed acceptance: ' + str(row.get('error', row.get('selection_reasons')))
            )
        case.retained = row


def repair_checked_links(case: Case) -> None:
    """Needs the retained KiCad-checked state. With checked opens left, repairs every split net from its
    checked groups in one native call (stages.checked_links_iteration); an accepted result is retained."""
    retained = case.retained
    if not retained['check']['missing_connection_records']:
        return
    with case.db.candidate(retained['checkpoint']) as trial:
        row = checked_links_iteration(trial, case.directory / 'checked-links', 5 + case.sequence_offset, retained,
                                      case.policy, case.route_seed)  # fmt: skip
        row['published_pngs'] = publish_png_sequence(row, case.directory / 'png')
        case.report['iterations'].append(row)
        if row['accepted']:
            case.retained = row
        if row.get('error') or row.get('operation', {}).get('error'):
            error = row.get('error', row.get('operation', {}).get('error'))
            case.report.setdefault('stage_failures', []).append(
                dict(board=case.board, seed=case.seed, stage='checked-links', error=error)
            )


def publish(case: Case) -> None:
    """Needs the retained state. Publishes its full board files (reusing the check of a check-only state),
    takes the final measurements and the pin-swap advisory, and sets the case status and opens."""
    from pcbdc.audits import advise_files

    report = case.report
    with case.db.candidate(case.retained['checkpoint']) as final:
        report['final_access'] = final.report()['package_access']
        if case.retained.get('artifacts') == 'check-only':
            row = review_iteration(final, case.directory / 'final', case.retained['sequence'], 'final-retained',
                                   previous=case.retained, reuse_checked=True)  # fmt: skip
            report['iterations'].append(row)
            report['final_render'] = row['render']
            if not row['accepted']:
                raise ValueError(
                    'Final publication failed acceptance: ' + str(row.get('error', row.get('selection_reasons')))
                )
            case.retained = row
    with case.db.candidate(case.retained['checkpoint']) as measured:
        case.collector.final(measured, case.retained)
    advisory = advise_files(case.bundle / 'design.json', case.retained['check']['raw_report'])
    if advisory:
        report['swap_advisory'] = advisory
    opens = case.retained['check']['missing_connection_records']
    report.update(retained=case.retained, opens=opens, status='checked-complete' if opens == 0 else 'checked-partial')


def measure_support_paths(case: Case) -> None:
    """Needs the published, KiCad-checked state. Measures the routed copper of every datasheet-need pair the
    compiler bound (pcbdc.sim.extract.support_paths) on that state's saved board: the routed-path rows of needs with
    path_mm or loop_nh replace their placeholder rows of the check (a Hard one that does not pass blocks the seed), and
    the copper of every pair is added to its pin-proximity row as a measurement. Without KiCad the rows are
    unverified."""
    from pcbdc.sim.extract import support_paths

    check = case.retained['check']
    raw = Path(check['raw_report'])
    board = raw.with_name(raw.name[: -len('.drc.json')] + '.kicad_pcb')
    started = time.perf_counter()
    found = support_paths(json.loads((case.bundle / 'design.json').read_text()), board)
    rows, notes = {r['id']: r for r in found['rows']}, {m['id']: m for m in found['measured']}
    requirements = []
    for r in check.get('requirements', []):
        if r['id'] in rows:
            r = rows[r['id']]
        elif r['id'] in notes and 'routed' not in (r.get('evidence') or {}):
            note = notes[r['id']]
            reason = f'{r.get("reason", "")}; {note["text"]}'
            r = dict(r, reason=reason, evidence=dict(r.get('evidence') or {}, routed=note))
        requirements.append(r)
    check['requirements'] = requirements
    check['blocking_requirements'] = [
        *(r for r in check.get('blocking_requirements', []) if r['id'] not in rows),
        *(r for r in requirements if r['id'] in rows and r['cls'] == 'hard' and r['status'] != 'pass'),
    ]
    case.report['support_paths'] = dict(board=str(board), rows=found['rows'], measured=found['measured'],
                                        seconds=time.perf_counter() - started)  # fmt: skip


def simulate_layout(case: Case) -> None:
    """Needs the published, KiCad-checked state. Evaluates the board's declared analyses (board.circuit.transient,
    .ac) on that state's saved board with its layout parasitics (pcbdc.sim, ngspice in a child process) and adds
    the layout rows to the case report and to the check's requirements, like the copper audits: a hard expectation
    that does not pass on the routed board blocks the seed. Without ngspice the rows are unverified."""
    from pcbdc.sim.extract import evaluate_layout

    check = case.retained['check']
    raw = Path(check['raw_report'])
    board = raw.with_name(raw.name[: -len('.drc.json')] + '.kicad_pcb')
    design = json.loads((case.bundle / 'design.json').read_text())
    started = time.perf_counter()
    rows = evaluate_layout(design, board)
    declared = {r['id']: r for r in json.loads(design['intent_json']).get('requirements', [])}
    found = []
    for row in rows:
        base = declared.get(row['id'].partition(':layout:')[0], {})
        found.append(dict(id=row['id'], cls=base.get('cls', 'hard'), text=base.get('text', ''), check='layout-sim',
                          status=row['status'], reason=row.get('reason', ''), evidence=row['evidence']))  # fmt: skip
    check['requirements'] = [*check.get('requirements', []), *found]
    check['blocking_requirements'] = [
        *check.get('blocking_requirements', []),
        *(r for r in found if r['cls'] == 'hard' and r['status'] != 'pass'),
    ]
    case.report['layout_simulation'] = dict(board=str(board), rows=found, seconds=time.perf_counter() - started)
    if case.recipe.sim_feedback:
        attribute_for_rounds(case, design, board, rows, found)


def attribute_for_rounds(
    case: Case, design: Design, board: Path, rows: Sequence[Report], found: Sequence[Report]
) -> None:
    """With sim_feedback: the attribution of each Hard layout row that fails or keeps less slack than
    sim_feedback_slack (pcbdc.sim.feedback), into the case report (layout_attribution) for the next round, and its
    proposals into sim-proposals.json in the case directory."""
    from pcbdc.sim.feedback import attribute_design, write_proposals

    threshold = case.recipe.sim_feedback_slack
    wanting = {r['id'] for r in found if r['cls'] == 'hard' and lowering.sim_wanting(r, threshold)}
    attributions = attribute_design(design, board, [r for r in rows if r['id'] in wanting], threshold)
    case.report['layout_attribution'] = attributions
    if attributions:
        write_proposals(case.directory / 'sim-proposals.json', 'attribution', case.board,
                        dict(attributions=attributions))  # fmt: skip


# ---- Part 3: loops around the stages ----


def run_seed(recipe: Recipe, library: Path | None, policy: Report, output: Path, board: str, seed: int) -> Report:
    """One (board, seed) case, in its own worker: the free-module and pin-swap bundle passes, the first pass
    through the stages, then the feedback rounds the recipe or the board asks for. Returns the best pass's
    report, with the rounds and their timing."""
    started = time.perf_counter()
    start_options(recipe, output, board, seed)
    try:
        base, poses, module_report = lowering.free_module_pass(recipe, library, policy, output, board, seed)
    except Exception as error:
        # A failed module pass fails this seed, not the run.
        case = dict(board=board, seed=seed, status='operation-failed', stage='module-placement', iterations=[],
                    error=dict(type=type(error).__name__, message=str(error)),
                    case_wall_s=time.perf_counter() - started)  # fmt: skip
        (output / board / f'seed-{seed}').mkdir(parents=True, exist_ok=True)
        save(output / board / f'seed-{seed}' / 'case.json', case)
        return case
    bundle = base
    if recipe.pin_swaps or recipe.coupling_weight != 1:
        bundle = lowering.pin_swap_pass(recipe, library, output, board, seed, base, poses)
    swap_s = time.perf_counter() - started
    case = run_case(recipe, library, policy, output, board, seed, bundle=bundle)
    if module_report:
        case['modules'] = module_report
        save(output / board / f'seed-{seed}' / 'case.json', case)
    design = json.loads((bundle / 'design.json').read_text())
    if lowering.scoped_rounds(design, 'congestion-feedback', 'rounds', recipe.congestion_feedback)[0]:
        best = congestion_rounds(recipe, library, policy, output, board, seed, case, bundle)
        best.update(pin_assignment_s=swap_s, campaign_case_s=time.perf_counter() - started)
        rounds = ', '.join(f'{r["seconds"] / 60:.1f} ({r["opens"]} opens)' for r in best['feedback_rounds'])
        total = best['campaign_case_s'] / 60
        print(f'seed {seed} total {total:.1f} min: pin swaps {swap_s / 60:.1f}, passes {rounds}', flush=True)
        return best
    best = power_rounds(recipe, library, policy, output, board, seed, case, design)
    best = sim_rounds(recipe, library, policy, output, board, seed, best, design)
    best = escape_rounds(recipe, library, policy, output, board, seed, best, bundle)
    best.update(pin_assignment_s=swap_s, campaign_case_s=time.perf_counter() - started)
    return best


def start_options(recipe: Recipe, output: Path, board: str, seed: int) -> None:
    """The engine options a case starts with, whatever ran before it in this process: the run's settings
    (engine.options.reset, marked when the run or its worker started) and the case's layout profile, so the
    free-module and pin-swap passes place exactly as the case's own placement stage does."""
    engine.options.reset()
    design = json.loads((output / 'bundles' / board / 'design.json').read_text())
    case_layout_profile(recipe, design, output, board, seed)
    if recipe.hard_power_width:
        names = hard_width_nets(json.loads(design['intent_json']))
        engine.options.set(hard_width_nets=','.join(names), hard_width_floor_pct=str(recipe.hard_power_width))


def hard_width_nets(intent: Mapping[str, Any]) -> list[str]:
    """The nets of one board with a declared power_width rule (the hard-width nets of a run)."""
    return sorted({item['net'] for item in intent.get('power_widths', [])})


def power_rounds(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    output: Path,
    board: str,
    seed: int,
    case: Report,
    design: Design,
) -> Report:
    """Power feedback: up to N more passes with placement pulls on the power legs whose checked drop is high
    (lowering.power_boosts), scoped as the recipe or the board's layout strategy says; keeps the best pass by
    power_rank. The rounds route the board's base bundle."""
    rounds, boosts, best = [case], [], case
    count, parts, nets = lowering.scoped_rounds(design, 'power-feedback', 'rounds', recipe.power_feedback)
    for round_ in range(1, count + 1):
        if 'retained' not in best:
            break
        boosts = lowering.scope_boosts(
            design, lowering.power_boosts(design, best['retained']['check'], boosts), parts, nets
        )
        if not boosts:
            break
        trial = run_case(recipe, library, policy, output, board, seed, boosts=boosts, round_=round_)
        rounds.append(trial)
        if power_rank(trial) < power_rank(best):
            best = trial
    best = dict(best)
    best['feedback_rounds'] = [
        dict(round=r.get('round', 0), rank=list(power_rank(r)), opens=r.get('opens'), boosts=len(r.get('boosts', [])))
        for r in rounds
    ]
    return best


def power_rank(case: Mapping[str, Any]) -> tuple[int, ...]:
    """Order of power-feedback passes: most passed power requirements, then fewest opens, then most
    sufficient drop targets."""
    if 'retained' not in case:
        return (1, 0, 10**9, 0)
    power = case['retained']['check']['connectivity'].get('power', {})
    passed = sum(r['status'] == 'pass' for r in power.get('requirements', []))
    sufficient = sum(t['status'] == 'sufficient' for c in power.get('cases', []) for t in c['targets'])
    return (0, -passed, case['retained']['check']['missing_connection_records'], -sufficient)


def sim_rounds(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    output: Path,
    board: str,
    seed: int,
    best: Report,
    design: Design,
) -> Report:
    """Simulation feedback: up to sim_feedback more passes while a Hard layout row fails (or keeps less slack than
    sim_feedback_slack). Each round turns the attribution of the best pass so far into stronger placement pulls
    between the parts at the ends of the blamed copper (lowering.sim_boosts, on top of the power boosts), places
    and routes the seed again and keeps the better pass by sim_rank. A round is skipped, with the reason, when
    nothing may drive it (models not reviewed, estimated copper, an action no engine channel expresses).
    Records each round under sim_feedback_rounds: what was found, what changed, the slack before and after."""
    if not recipe.sim_feedback:
        return best
    records, boosts = [], [tuple(b) for b in best.get('boosts', [])]
    number = 1 + max([r.get('round', 0) for r in best.get('feedback_rounds', [])] + [best.get('round', 0)])
    for _ in range(recipe.sim_feedback):
        before = lowering.sim_state(best, recipe.sim_feedback_slack)
        if 'retained' not in best or not before['wanting']:
            break
        found = lowering.sim_boosts(design, best.get('layout_attribution', []), boosts)
        record = dict(round=number, found=found['found'], changed=found['changed'], skipped=found['skipped'],
                      slack_before=before['rows'])  # fmt: skip
        records.append(record)
        if not found['changed']:
            record['status'] = 'skipped: nothing may drive this round automatically; the proposals are written'
            break
        trial = run_case(recipe, library, policy, output, board, seed, boosts=found['boosts'], round_=number)
        record.update(slack_after=lowering.sim_state(trial, recipe.sim_feedback_slack)['rows'],
                      opens=trial.get('opens'), status=trial.get('status'))  # fmt: skip
        record['kept'] = lowering.sim_rank(trial) < lowering.sim_rank(best)
        if record['kept']:
            best = trial
        boosts, number = found['boosts'], number + 1
    best = dict(best)
    best['sim_feedback_rounds'] = records
    for r in records:
        print(f'seed {seed} sim round {r["round"]}: ' + lowering.sim_round_text(r), flush=True)
    return best


def congestion_rounds(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    output: Path,
    board: str,
    seed: int,
    case: Report,
    bundle: Path,
) -> Report:
    """Congestion feedback: up to N more passes with placement halos around the checked opens
    (stages.congestion_halos), on the declared scope's parts only when a layout strategy declares one; keeps
    the pass with fewest opens."""
    rounds, halos, best = [case], [], case
    design = json.loads((bundle / 'design.json').read_text())
    count, scope, _ = lowering.scoped_rounds(design, 'congestion-feedback', 'rounds', recipe.congestion_feedback)
    for round_ in range(1, count + 1):
        if 'retained' not in best or not best['opens']:
            break
        halos = lowering.congestion_halos(library, bundle, best['retained'], halos)
        if scope is not None:
            halos = [(part, nm) for part, nm in halos if part in scope]
            if not halos:
                break
        trial = run_case(recipe, library, policy, output, board, seed, halos=halos, round_=round_, bundle=bundle)
        rounds.append(trial)
        if 'retained' in trial and trial['opens'] < best['opens']:
            best = trial
    best = dict(best)
    best['feedback_rounds'] = [
        dict(round=r.get('round', 0), opens=r.get('opens'), halos=len(r.get('halos', [])), status=r.get('status'),
             seconds=round(r.get('case_wall_s', 0), 1))
        for r in rounds
    ]  # fmt: skip
    return best


def escape_rounds(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    output: Path,
    board: str,
    seed: int,
    best: Report,
    bundle: Path,
) -> Report:
    """Escape feedback: up to escape_feedback more passes while the checked board has a stuck pad (no copper at
    all) with a free part standing in front of it (pcbdc.diagnose.stuck_pad_blockers). Each round adds a placement
    halo on those parts (0.5 mm a round, at most 1.5 mm), places and routes the seed again, and keeps the pass
    with fewer opens. Parts stay in their windows, so the design's intent is unchanged. Records each round under
    escape_feedback_rounds: the parts and pads, the halos, the opens before and after, whether it was kept."""
    from pcbdc.diagnose import stuck_pad_blockers

    if not recipe.escape_feedback:
        return best
    records, halos = [], dict(tuple(h) for h in best.get('halos', []))
    number = 1 + max([r.get('round', 0) for r in best.get('feedback_rounds', [])] + [best.get('round', 0)])
    for _ in range(recipe.escape_feedback):
        if 'retained' not in best or not best.get('opens'):
            break
        found = stuck_pad_blockers(library, bundle, best['retained'])
        if not found:
            records.append(dict(round=number, status='skipped: no free part stands in front of a stuck pad'))
            break
        for row in found:
            halos[row['component']] = min(1_500_000, halos.get(row['component'], 0) + 500_000)
        trial = run_case(recipe, library, policy, output, board, seed, halos=sorted(halos.items()), round_=number,
                         bundle=bundle)  # fmt: skip
        record = dict(round=number, parts=[dict(part=r['part'], pads=r['pads'], halo_nm=halos[r['component']])
                                           for r in found], opens_before=best.get('opens'),
                      opens=trial.get('opens'), status=trial.get('status'))  # fmt: skip
        record['kept'] = 'retained' in trial and trial['opens'] < best['opens']
        records.append(record)
        print(
            f'seed {seed} escape round {number}: halos on {", ".join(r["part"] for r in found)}; opens '
            f'{record["opens_before"]} -> {record["opens"]}' + (' (kept)' if record['kept'] else ''),
            flush=True,
        )
        if record['kept']:
            best = trial
        number += 1
    best = dict(best)
    best['escape_feedback_rounds'] = records
    return best


# ---- Part 4: recipes ----


def option(
    default: Any,
    meaning: str,
    *,
    choices: Sequence[Any] | None = None,
    within: tuple[float | None, float | None] = (None, None),
    flag: str | None = None,
    kind: str | None = None,
) -> Any:
    """One recipe option: its default, its one-line meaning, and optionally its choices, inclusive bounds
    (low, high), a flag name other than the field's, and a kind (bool, int, float, str or dict) when the
    default does not show it."""
    kind = kind or type(default).__name__
    metadata = dict(meaning=meaning, choices=choices, low=within[0], high=within[1], flag=flag, kind=kind)
    if isinstance(default, dict):
        return field(default_factory=dict, metadata=metadata)
    return field(default=default, metadata=metadata)


@dataclass(frozen=True)
class Recipe:
    """Every option of a run, with its default and meaning; a recipe is one value for each. The command-line
    flags are generated from this table (an underscore becomes a dash; a yes/no option also has --no-NAME).
    OPTION_GROUPS names the help group that starts at a field."""

    # placement
    joint_placement: bool = option(False, 'multi-start joint placement with annealing (else the simple placer)')
    cluster_placement: bool = option(True, 'owner-relative cluster slots with a reserved lane; sets passive levers')
    cluster_gap_um: int = option(600, 'gap from owner courtyard to member courtyard in the cluster solve')
    passive_levers: bool = option(False, 'passive-component levers in compile and placement')
    escape_scale_pct: int = option(0, 'pin-density-scaled escape halo (0 = fixed 0.4 mm)', within=(0, 400))
    inflation_pct: int = option(0, 'coarse-congestion halo inflation in annealing (0 = off)', within=(0, 400))
    route_demand: float = option(0.0, 'cost per mm^2 of part body over congested tiles (0 = off)', within=(0, None))
    bin_density: float = option(0.0, 'bin density weight in annealing (0 = off)', within=(0, None))
    bin_target: float = option(0.7, 'target bin utilization for bin_density', within=(0, 1))
    hard_fanout_halo: bool = option(False, "keep other parts out of a declared fanout's ring zone")
    placement_trials: int = option(1, 'place with K sub-seeds, keep the cheapest quick trial plan', within=(1, None))
    pin_locality: bool = option(False, 'bounded legal moves toward unmet pin-locality targets')
    pin_swaps: bool = option(False, 'assign declared pin-swap groups to a first placement, route that netlist')
    coupling_weight: float = option(1.0, 'multiplier of the soft relationship weights', within=(0.5, 3))
    build_args: dict = option({}, "keyword for the board's build(); JSON values are parsed", flag='build_arg')
    # routing
    router: str = option(
        'negotiated', 'negotiated plan realized as copper, or guided', choices=('negotiated', 'guided')
    )
    planner: str = option(
        'negotiated', 'planner of repair plans and the guided router', choices=('negotiated', 'coordinated')
    )
    global_grid_um: str = option(
        '100', 'plan pitch; auto = 50 um with pad pitch < 0.5 mm', choices=('auto', '50', '100', '200')
    )
    negotiated_rounds: int = option(3, 're-plan and realize the remaining opens up to N times', within=(1, 6))
    layer_direction_bias: int = option(0, "cost (% of a step) against a layer's preferred axis", within=(0, 400))
    fanout_first: str = option(
        'auto', 'escapes before the plan (docs/flow.md)', choices=('off', 'small', 'auto', 'fine-pitch')
    )
    trial_reseeds: int = option(0, 'retry a rejected fanout trial with up to N other route seeds', within=(0, 8))
    fanout_trial_seconds: float = option(
        120.0, 'budget for finding the sides at fault in a fanout trial', within=(0, None)
    )
    fast_fanout_trial: bool = option(False, 'keep all escapes after a rejected fanout trial (quick, more opens)')
    plane_taps_first: bool = option(True, 'terminals of plane nets try an exact plane tap first')
    co_route_power: bool = option(False, 'plan power nets at their preferred width with the signals')
    hard_power_width: int = option(0, 'power_width nets keep this % of their width (co_route_power)', within=(0, 100))
    power_skeleton: bool = option(False, 'route the declared-priority power nets as their own stage first')
    rails: str = option(
        'legacy',
        'power rails as a whole: legacy, or planned at width with refined placement (docs/flow.md)',
        choices=('legacy', 'planned'),
    )
    rail_orders: int = option(None, 'planned rails: plan N net orders, keep the cheapest (0 = one order)',
                              within=(0, 64), kind='int')  # fmt: skip
    rail_refine: bool = option(None, 'refine placement of power-net parts by the global plan (default: rails)',
                               kind='bool')  # fmt: skip
    rail_refine_orders: int = option(1, 'net orders of each plan that judges a refinement move', within=(1, 64))
    rail_refine_plans: int = option(150, 'plan budget of the rail placement refinement', within=(1, 10_000))
    rail_refine_seconds: float = option(
        300.0,
        'the refinement gives up after this long (a safety net, rail_refine_plans is its budget)',
        within=(0, None),
    )
    rail_corridors: bool = option(None, 'room for a preferred-width trunk beside power pads (default: rails)',
                                  kind='bool')  # fmt: skip
    rail_light: bool = option(None, 'plan near-zero-current pads of power nets narrow (default: rails)', kind='bool')
    rail_body_pct: int = option(None, 'planner: price of a track under a part body, % of a step (0 = off, planned: 200)',
                                within=(0, 10_000), kind='int')  # fmt: skip
    rail_root: bool = option(False, 'planner: grow each power net from its root pad')
    rail_pad_access: bool = option(None, 'planner: wide trunks enter power pads along their edges (default: rails)',
                                   kind='bool')  # fmt: skip
    critical_first: bool = option(False, 'route pair and plane-reference nets right after the links')
    pairs: bool = option(False, 'route declared pairs as one fat trace, split into two tracks')
    pair_cleanup: bool = option(True, 'clean up copper before a pair is measured and matched')
    pair_match: bool = option(True, 'length-match a pair to 60 % of its skew limit')
    local_connections: bool = option(False, 'route achieved pin-locality pairs before package access')
    probe: bool = option(True, 'a small-budget routing pass before the finish')
    polish: bool = option(False, 'final polish: straighten runs, widen necks, stitch power vias')
    copper_cleanup: str = option(
        'boundaries', 'prune copper around planning and routing', choices=('boundaries', 'off')
    )
    access_feedback: bool = option(False, 'guided router: replace generated access after failures')
    trial_transition_banks: bool = option(False, 'experimental transition refinement in package access')
    trial_conflict_nodes: int = option(32, 'local conflict search in package access (0 = off)', within=(0, 128))
    fanout_distance_multiplier: float = option(1.0, 'scale of escape stand-off and tails', within=(0.5, 3))
    search_flags: int = option(0, '1: connection slice, 2: 128 attachment goals, 3: both', within=(0, 3))
    net_order: str = option('hash', 'order of equal-priority nets', choices=('hash', 'density', 'short'))
    repair_mode: str = option(
        'blockers', 'rip-up of the finish repairs', choices=('blockers', 'regional', 'negotiated')
    )
    layout_profile: str = option(None, 'layout profile: a JSON path or a name in benchmarks/profiles', kind='str')
    pretty: float = option(None, 'pretty value of the layout profile (0 default look, 1 full)', kind='float')
    engine_options: dict = option({}, 'engine option for the whole run (engine.options.known())', flag='engine_option')
    # work budgets (the other stage budgets are BUDGETS)
    global_seconds: float = option(0.0, 'global plan budget (0 = 120 s negotiated, 30 s guided)', within=(0, None))
    global_iterations: int = option(0, 'global plan iterations (0 = 4; negotiated at least 60)', within=(0, 100))
    finish_seconds: float = option(10.0, 'finish deadline per routing call', within=(0, None))
    finish_expansions: int = option(2_000_000, 'finish search budget, shared with repairs', within=(1, 100_000_000))
    repair_trials: int = option(0, 'coupled-repair transactions in the finish (0 = engine default)', within=(0, 10_000))
    repair_nets: int = option(0, 'nets per repair transaction (0 = engine default)', within=(0, 16))
    budget_scale: dict = option(
        {},
        'scale a stage budget, work and time: placement, fanout_trial, global or finish (NAME=FACTOR)',
        flag='budget_scale',
    )
    # checks
    kicad_check: str = option(
        'final', 'final: one KiCad review at the end; all: after every stage', choices=('final', 'all')
    )
    checked_links: bool = option(True, 'repair the opens of the KiCad check from its groups')
    layout_sim: bool = option(False, "evaluate the declared analyses on each seed's routed board (ngspice)")
    ffc_entry: bool = option(True, 'fail a placement whose cable connectors do not face a board edge')
    kicad_priority: str = option(None, 'KiCad CPU priority (background with workers > 1)',
                                 choices=('utility', 'background', 'normal'), kind='str')  # fmt: skip
    # feedback rounds
    power_feedback: int = option(0, 'up to N more passes pulling checked power legs together', within=(0, None))
    sim_feedback: int = option(
        0, 'up to N more passes pulling together the parts whose copper a failing layout row blames', within=(0, 3)
    )
    sim_feedback_slack: float = option(
        0.0, 'a Hard layout row with less slack than this share of its limit also starts a round', within=(0.0, 1.0)
    )
    congestion_feedback: int = option(0, 'up to N more passes with halos around checked opens', within=(0, 5))
    escape_feedback: int = option(
        0, 'up to N more passes with a halo on the free parts standing in front of stuck pads', within=(0, 3)
    )
    # output
    workers: int = option(1, 'cases run in parallel processes', within=(1, 8))
    artifacts: str = option('lean', 'what a run keeps (pcbdc.artifacts)', choices=ARTIFACT_LEVELS)
    access_diagnostics: str = option('summary', 'full: keep package-access alternatives', choices=('summary', 'full'))
    replay: bool = option(False, 'write replay.pdcr: sources, engine and command of the run')
    summary: bool = option(True, 'write summary.md and summary.json (pcbdc.diagnose) at the end of the run')

    def check(self) -> None:
        """Raise ValueError for a value outside its choices or bounds, or for options that exclude each other."""
        for f in fields(self):
            value, meta = getattr(self, f.name), f.metadata
            if value is None:
                continue
            if meta['choices'] and value not in meta['choices']:
                raise ValueError(f'{f.name}: {value!r} is not one of {", ".join(meta["choices"])}')
            if meta['low'] is not None and value < meta['low'] or meta['high'] is not None and value > meta['high']:
                raise ValueError(f'{f.name}: {value} is outside {meta["low"]}..{meta["high"]}')
        if self.co_route_power and (self.router != 'negotiated' or self.power_skeleton):
            raise ValueError('co_route_power needs the negotiated router and replaces power_skeleton')
        if self.rails == 'planned' and (self.router != 'negotiated' or self.power_skeleton):
            raise ValueError('rails = planned needs the negotiated router and replaces power_skeleton')
        if self.sim_feedback and not self.layout_sim:
            raise ValueError('sim_feedback needs layout_sim: the rounds act on the layout simulation of each seed')
        for name, factor in self.budget_scale.items():
            if name not in SCALED_STAGES:
                raise ValueError(f'budget_scale: {name!r} is not one of {", ".join(SCALED_STAGES)}')
            if not isinstance(factor, (int, float)) or not 0 < factor <= 20:
                raise ValueError(f'budget_scale: {name}={factor!r} must be a number in (0, 20]')


# The help group that starts at each of these Recipe fields.
OPTION_GROUPS = dict(joint_placement='placement', router='routing', global_seconds='work budget',
                     kicad_check='check', power_feedback='feedback round', workers='output')  # fmt: skip

# The built-in recipes, as values that differ from the defaults (or from the recipe they extend).
RECIPES = {
    # Every board but the densest: joint placement with pin swaps, two fanout reseeds, polish, no probe, a long
    # finish with many repair transactions, and no cable-entry requirement (snap-off boards face each other).
    'small': dict(
        workers=4,
        checked_links=False,
        kicad_priority='utility',
        trial_reseeds=2,
        polish=True,
        probe=False,
        repair_trials=256,
        finish_seconds=240.0,
        ffc_entry=False,
        joint_placement=True,
        pin_swaps=True,
        rails='planned',
    ),
    # Dense boards (main controller boards): congestion-aware placement with hard fanout clearances, power nets
    # co-routed at their width (hard at 50 %), critical nets first, cable connectors at a board edge.
    'dense': dict(
        extends='small',
        repair_trials=128,
        finish_seconds=120.0,
        ffc_entry=True,
        co_route_power=True,
        hard_fanout_halo=True,
        escape_scale_pct=100,
        inflation_pct=100,
        route_demand=3000.0,
        bin_density=1000.0,
        bin_target=0.6,
        hard_power_width=50,
        critical_first=True,
        rails='legacy',  # not validated on dense boards yet; try --rails planned
        # Under rails = planned: each net order is a whole negotiation (about 30 ms on a 14-part board, seconds on a
        # dense one), and the fanout trials plan too, so 24 orders could multiply a dense board's planning time
        # by 24; four orders keep most of the gain (the seeded order, both root-current orders and one shuffle).
        rail_orders=4,
    ),
}
DEFAULT_RECIPE = 'small'


def project_recipes(project: Path | str | None = None) -> dict:
    """The [recipe.NAME] tables of the project's pcbdc.toml, {} without a project or recipes."""
    try:
        root = Project.open(project).root
    except ValueError:
        return {}
    tables = tomllib.loads((root / 'pcbdc.toml').read_text()).get('recipe', {})
    clash = sorted(set(tables) & set(RECIPES))
    if clash:
        raise ValueError(f'pcbdc.toml redefines the built-in recipe {", ".join(clash)}; give it another name')
    return tables


def recipe_values(name: str, table: Mapping[str, Mapping[str, Any]]) -> dict:
    """The option values of recipe `name` in `table`, with what it extends filled in (no defaults)."""
    chain, values = [], {}
    while name is not None:
        if name not in table:
            raise ValueError(f'Unknown recipe {name!r}; known: {", ".join(sorted(table))}')
        if name in chain:
            raise ValueError('Recipe inheritance loops: ' + ' -> '.join(chain + [name]))
        chain.append(name)
        name = table[name].get('extends')
    for link in reversed(chain):
        values.update({k.replace('-', '_'): v for k, v in table[link].items() if k != 'extends'})
    return values


def make_recipe(values: Mapping[str, Any]) -> Recipe:
    """A checked Recipe from option values (unknown names and wrong types are errors)."""
    known = {f.name: f for f in fields(Recipe)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ValueError('Unknown recipe option ' + ', '.join(unknown))
    typed = {}
    for name, value in values.items():
        kind = known[name].metadata['kind']
        if value is None or kind == 'str' and isinstance(value, str) or kind == 'dict' and isinstance(value, dict):
            typed[name] = value
        elif kind == 'bool' and isinstance(value, bool):
            typed[name] = value
        elif kind == 'int' and isinstance(value, int) and not isinstance(value, bool):
            typed[name] = value
        elif kind == 'float' and isinstance(value, (int, float)) and not isinstance(value, bool):
            typed[name] = float(value)
        else:
            raise ValueError(f'{name}: expected {kind}, got {value!r}')
    recipe = Recipe(**typed)
    recipe.check()
    return recipe


def load_recipe(
    name: str | None = None, overrides: Mapping[str, Any] | None = None, project: Path | str | None = None
) -> Recipe:
    """Recipe `name` (default 'small'; a built-in one or one from pcbdc.toml) with `overrides` applied."""
    table = dict(RECIPES, **project_recipes(project))
    values = recipe_values(name or DEFAULT_RECIPE, table)
    for key, value in (overrides or {}).items():
        values[key] = dict(values.get(key, {}), **value) if isinstance(value, dict) else value
    return make_recipe(values)


def recipe_flags(parser: argparse.ArgumentParser) -> None:
    """Add one flag per Recipe option to `parser`, in help groups; a flag that is not given leaves the
    recipe's value (argparse.SUPPRESS)."""
    group = parser
    for f in fields(Recipe):
        meta = f.metadata
        if f.name in OPTION_GROUPS:
            group = parser.add_argument_group(OPTION_GROUPS[f.name] + ' options')
        name = '--' + (meta['flag'] or f.name).replace('_', '-')
        default = f.default if f.default is not dataclasses.MISSING else {}
        helptext = f'{meta["meaning"]} (default {default})' if default not in (None, {}) else meta['meaning']
        kw = dict(dest=f.name, default=argparse.SUPPRESS, help=helptext.replace('%', '%%'))
        if meta['kind'] == 'bool':
            kw['action'] = argparse.BooleanOptionalAction
        elif meta['kind'] == 'dict':
            kw.update(action='append', metavar='NAME=VALUE')
        else:
            kw.update(type=dict(int=int, float=float, str=str)[meta['kind']], choices=meta['choices'])
            kw['metavar'] = dict(int='N', float='X', str='TEXT')[meta['kind']]
            if meta['choices']:
                kw['metavar'] = '{' + ','.join(meta['choices']) + '}'
        group.add_argument(name, **kw)


def recipe_overrides(args: argparse.Namespace) -> dict:
    """The recipe options given on the command line: {name: value}; NAME=VALUE flags become dictionaries
    (build arguments parsed as JSON where they parse, engine option names without a PCBDC_ prefix)."""
    given = {}
    for f in fields(Recipe):
        if not hasattr(args, f.name):
            continue
        value = getattr(args, f.name)
        if f.metadata['kind'] == 'dict':
            pairs = dict(item.split('=', 1) for item in value)
            if f.name == 'build_args':
                value = {key: _json_or_text(text) for key, text in pairs.items()}
            elif f.name == 'budget_scale':
                value = {key: _json_or_text(text) for key, text in pairs.items()}
            else:
                value = {key.removeprefix('PCBDC_').lower(): text for key, text in pairs.items()}
        given[f.name] = value
    return given


def _json_or_text(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


# ---- Part 5: the run ----

# The base work budgets of the routing stages; the recipe's budget options adjust them (run_policy).
BUDGETS = {
    'version': 1,
    'global': {'grid_nm': 200000, 'seconds': 30, 'expansions': 100000000, 'connection_expansions': 1000000,
               'iterations': 4},
    'probe': {'seconds': 5, 'expansions': 5000, 'predicates': 100000, 'grid_nm': 100000},
    'finish': {'seconds': 10, 'expansions': 2000000, 'predicates': 20000000, 'grid_nm': 100000},
    'feedback': {'seconds': 5, 'expansions': 200000, 'predicates': 2000000, 'grid_nm': 100000},
    'feedback_rounds': 2,
}  # fmt: skip


# The stages budget_scale may scale, and what it scales: the stage's work budget and its time limit together.
SCALED_STAGES = {
    'placement': 'annealing moves (3 M) and the time limit (120 s) of joint placement',
    'fanout_trial': 'fanout_trial_seconds',
    'global': 'global_seconds and global_iterations (their defaults when 0)',
    'finish': 'finish_seconds and finish_expansions',
}


def scaled_budgets(recipe: Recipe) -> Recipe:
    """The recipe with budget_scale applied to the recipe fields of the stages it names (placement is scaled
    where it is placed, lowering.place_joint). Without budget_scale the recipe itself."""
    scale = recipe.budget_scale
    if not scale:
        return recipe
    changes = {}
    if 'fanout_trial' in scale:
        changes['fanout_trial_seconds'] = recipe.fanout_trial_seconds * scale['fanout_trial']
    if 'finish' in scale:
        changes['finish_seconds'] = recipe.finish_seconds * scale['finish']
        changes['finish_expansions'] = min(100_000_000, round(recipe.finish_expansions * scale['finish']))
    if 'global' in scale:
        negotiated = recipe.router == 'negotiated'
        changes['global_seconds'] = (recipe.global_seconds or (120 if negotiated else 30)) * scale['global']
        changes['global_iterations'] = min(
            100, round((recipe.global_iterations or (60 if negotiated else 4)) * scale['global'])
        )
    return dataclasses.replace(recipe, **changes)


def run_policy(recipe: Recipe) -> dict:
    """The stage budgets of a run: BUDGETS with the recipe's budget and routing options applied."""
    policy = deepcopy(BUDGETS)
    policy['copper_cleanup'] = recipe.copper_cleanup
    if recipe.global_iterations:
        policy['global']['iterations'] = recipe.global_iterations
    policy['finish']['seconds'] = recipe.finish_seconds
    # Repairs share the finish search budget.
    policy['finish']['expansions'] = recipe.finish_expansions
    policy['finish']['predicates'] = max(policy['finish']['predicates'], 10 * recipe.finish_expansions)
    for stage in ('probe', 'finish'):
        if recipe.net_order != 'hash':
            policy[stage]['net_order'] = recipe.net_order
        if recipe.search_flags:
            policy[stage]['search_flags'] = recipe.search_flags
    if recipe.repair_trials:
        policy['finish']['repair_trials'] = recipe.repair_trials
    if recipe.repair_nets:
        policy['finish']['repair_nets'] = recipe.repair_nets
    if recipe.repair_mode != 'blockers':
        policy['finish']['repair_mode'] = recipe.repair_mode
    if recipe.router == 'negotiated':
        policy['negotiated_rounds'] = recipe.negotiated_rounds
        policy['global'].update(
            seconds=recipe.global_seconds or 120,
            iterations=max(policy['global']['iterations'], 60),
            connection_expansions=1000000,
            expansions=100000000,
        )
    elif recipe.global_seconds:
        policy['global']['seconds'] = recipe.global_seconds
    return policy


def rail_settings(recipe: Recipe) -> dict:
    """The power-rail switch in one place: what `rails` implies for each part, with the part's own recipe
    option winning where it is given (None = not given). legacy sets none of the new engine options. planned
    plans power nets at their preferred width (as co_route_power), priced by resistance and bends, the
    cheapest of rail_orders net orders, polishes rails where polish is on, plans light pads narrow
    (audits.light_pads, per case), prices track under part bodies, lets trunks enter pads along their edges,
    refines placement by the plan (lowering.refine_rails) and asks for corridors beside trunk pads. rail_orders acts only under planned: a built-in recipe may set it (dense)
    without changing that recipe's legacy behaviour."""
    planned = recipe.rails == 'planned'

    def given(value, implied):
        return implied if value is None else value

    engine_options = {}
    if planned:
        orders = given(recipe.rail_orders, 24)
        engine_options.update(rail_cost='1', rail_bend_nm='1000000')
        if orders:
            engine_options['rail_orders'] = str(orders)
        if recipe.polish:
            engine_options['polish_rails'] = '1'
    if body := given(recipe.rail_body_pct, 200 if planned else 0):
        engine_options['rail_body_pct'] = str(body)
    if recipe.rail_root:
        engine_options['rail_root'] = '1'
    if given(recipe.rail_pad_access, planned):
        engine_options['rail_pad_access'] = '1'
    return dict(
        planned=planned,
        co_route=recipe.co_route_power or planned,
        light=given(recipe.rail_light, planned),
        refine=given(recipe.rail_refine, planned),
        corridors=given(recipe.rail_corridors, planned),
        engine_options=engine_options,
    )


def engine_settings(recipe: Recipe) -> dict:
    """The engine options a recipe sets for the whole run, before anything is compiled or placed (the
    power-rail options from rail_settings; an explicit engine option wins over them)."""
    options = {}
    if recipe.layout_profile:
        options['layout_profile'] = recipe.layout_profile
    if recipe.polish:
        options['polish'] = '1'
    rails = rail_settings(recipe)
    options.update(rails['engine_options'])
    options.update(recipe.engine_options)
    if rails['co_route']:
        options['plan_power_widths'] = '2' if recipe.hard_power_width else '1'
    if recipe.router == 'negotiated' and recipe.layer_direction_bias:
        options['layer_direction_bias'] = str(recipe.layer_direction_bias)
    if recipe.passive_levers or recipe.cluster_placement:
        options['passive_levers'] = '1'
        if recipe.cluster_placement:
            options.update(cluster_placement='1', cluster_gap_um=str(recipe.cluster_gap_um))
    return options


def resolve_profile(recipe: Recipe) -> Recipe:
    """The recipe with its layout profile as a path: a JSON file, or a name under pcbdc's benchmarks/profiles."""
    if not recipe.layout_profile:
        return recipe
    path = Path(recipe.layout_profile)
    if not path.exists():
        path = ENGINE_ROOT / 'benchmarks/profiles' / (recipe.layout_profile + '.json')
    if not path.exists():
        raise ValueError(f'Layout profile not found: {recipe.layout_profile}')
    return dataclasses.replace(recipe, layout_profile=str(path.resolve()))


def _run_indexed(item):
    """Pool helper: (index, job) -> (index, run_seed(*job)), so results can arrive out of order."""
    i, job = item
    return i, run_seed(*job)


def _report_seed_done(case, n, total, started):
    """One progress line as a seed finishes: board, seed, status, opens, minutes since the run started."""
    print(
        f'done {n}/{total}: {case["board"]} s{case["seed"]} {case["status"]} opens {case.get("opens")} '
        f'({(time.perf_counter() - started) / 60:.1f} min)',
        flush=True,
    )


def run_boards(
    boards: Sequence[str],
    seeds: Sequence[int],
    recipe: Recipe,
    output: Path | str,
    *,
    recipe_name: str = DEFAULT_RECIPE,
    argv: Sequence[str] = (),
) -> dict:
    """Run every (board, seed) case of `boards` under `recipe` into the new directory `output`; returns the run
    report (also saved as report.json). The native library is copied into output/reproduction first, and with a
    replay package or above the lean artifact level so are the sources (pcbdc and the project); each board is
    compiled once into output/bundles/<board>."""
    recipe = scaled_budgets(resolve_profile(recipe))
    os.environ[ARTIFACT_ENV] = recipe.artifacts  # workers inherit the level
    if recipe.workers > 1:
        # Parallel KiCad stays mostly on the efficiency cores unless the recipe says otherwise.
        os.environ.setdefault('PCBDC_KICAD_PRIORITY', recipe.kicad_priority or 'background')
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    root = Project.open().root
    sources = source_inventory(root)
    for relative in sources if keeps_sources(recipe.artifacts, recipe.replay) else ():
        target = output / 'reproduction/source' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_trial_file(source_path(root, relative), target)
    built = build_root() / engine.LIBRARY_NAME
    library = output / 'reproduction/source/build' / built.name
    library.parent.mkdir(parents=True)
    copy_trial_file(built, library)
    copy_trial_file(build_root() / 'build-info.json', library.parent / 'build-info.json')
    policy = run_policy(recipe)
    engine.options.set(**engine_settings(recipe))
    report = run_report(recipe, recipe_name, boards, seeds, sources, library, policy)
    started = time.perf_counter()
    try:
        compile_boards(recipe, boards, output, report)
        jobs = [(recipe, library, policy, output, b, s) for b in boards for s in seeds]
        if recipe.workers > 1:
            # Independent cases in separate processes (own native library handle and KiCad worker).
            context = multiprocessing.get_context('spawn')
            snapshot = engine.options.snapshot()
            # A worker runs several cases; each starts from the run's options (start_options).
            with context.Pool(recipe.workers, initializer=init_native_worker, initargs=(4, snapshot)) as pool:
                # Results as they finish (a line per seed, so a long run reports early); the report keeps job order.
                done = {}
                for i, case in pool.imap_unordered(_run_indexed, list(enumerate(jobs))):
                    done[i] = case
                    _report_seed_done(case, len(done), len(jobs), started)
                results = [done[i] for i in range(len(jobs))]
        else:
            results = []
            for job in jobs:
                results.append(run_seed(*job))
                _report_seed_done(results[-1], len(results), len(jobs), started)
        for case in results:
            report['cases'].append(case)
            report['failures'].extend(case.pop('stage_failures', []))
            if case.get('error'):
                report['failures'].append(dict(board=case['board'], seed=case['seed'], error=case['error']))
            print(case['board'], 'seed', case['seed'], case['status'], 'opens', case.get('opens'), flush=True)
            if case.get('swap_advisory'):
                print('  WARNING pin-swap advisory:', case['swap_advisory']['message'], flush=True)
        if recipe.artifacts == 'lean':
            report['bundle_dedupe'] = dedupe_bundles(output / 'bundles')
        report['summary_lines'] = summary_lines(report['cases'])
    finally:
        report.update(wall_s=time.perf_counter() - started, source_unchanged=source_inventory(root) == sources)
        save(output / 'report.json', report)
        if recipe.replay:
            try:
                report['replay_package'] = package_campaign(output, argv=list(argv))
            except Exception as error:
                report['replay_error'] = dict(type=type(error).__name__, message=str(error))
            report['wall_s'] = time.perf_counter() - started
            save(output / 'report.json', report)
        if recipe.summary:
            write_summary(output)
    return report


def write_summary(output: Path) -> None:
    """Write summary.md and summary.json of a finished run (pcbdc.diagnose) and print its headline and a line
    per board; a failure here is printed and never fails the run."""
    from pcbdc import diagnose

    try:
        lines = diagnose.write(diagnose.summarise(output))
        print('\n'.join(lines + [f'summary: {output / "summary.md"}']), flush=True)
    except Exception as error:
        print(f'summary not written: {type(error).__name__}: {error}', flush=True)


def compile_boards(recipe: Recipe, boards: Iterable[str], output: Path, report: Report) -> None:
    """Compile each board once into output/bundles/<board> (before the workers start: compiling from every
    worker raced on the shared asset cache), then record the hard-width nets, trunk minimums, branch
    currents and the run's engine options in the report."""
    for board in boards:
        report['compilation'][board] = write_bundle(
            board, output / 'bundles' / board, recipe.build_args or None,
            transform=lambda data: lowering.prepare_pair_routing(data, recipe.pairs or recipe.critical_first),
        )  # fmt: skip
    intents = {b: json.loads(json.loads((output / 'bundles' / b / 'design.json').read_text())['intent_json'])
               for b in boards}  # fmt: skip
    if recipe.hard_power_width:
        # Hard widths apply to the nets with a declared power_width rule, not to every net with a preferred width;
        # each board's own nets, set per case (start_options): one board's rule never reaches a net of the same
        # name on another board of the run.
        report['hard_width_nets'] = {b: hard_width_nets(i) for b, i in intents.items()}
    report['trunk_minimums'] = {
        b: trunk_minimum_table(i.get('trunk_minimums', {}).get('nets', [])) for b, i in intents.items()
    }
    report['branch_currents'] = {
        b: branch_current_table(i.get('branch_currents', {}).get('nets', [])) for b, i in intents.items()
    }
    report['engine_options'] = engine.options.snapshot()  # run settings; stages add their own per call
    engine.options.mark()  # every case starts from these (start_options)
    report['readiness'] = {}
    for board in boards:
        found = layout_readiness(json.loads((output / 'bundles' / board / 'design.json').read_text()))
        report['readiness'][board] = found
        serious = [f for f in found if f['severity'] in ('error', 'warning')]
        for f in serious[:5]:
            print(f'{board}: {f["severity"]} {f["check"]}: {f["text"]}', flush=True)
        if len(serious) > 5:
            print(f'{board}: {len(serious) - 5} more layout findings in report.json readiness', flush=True)


def run_report(
    recipe: Recipe,
    recipe_name: str,
    boards: Sequence[str],
    seeds: Sequence[int],
    sources: Mapping[str, str],
    library: Path | None,
    policy: Report,
) -> dict:
    """The run report before any case has run."""
    planner_views = recipe.artifacts in ('planner', 'all')
    return dict(
        kind='fresh-authored-source-to-checked-board',
        recipe=recipe_name,
        options=dataclasses.asdict(recipe),
        sources=sources,
        artifacts=recipe.artifacts,
        library_sha256=file_digest(library),
        machine=machine_profile(),
        policy=policy,
        boards=list(boards),
        seeds=list(seeds),
        planner=recipe.planner,
        trial_transition_banks=recipe.trial_transition_banks,
        trial_conflict_nodes=recipe.trial_conflict_nodes,
        skip_checked_links=not recipe.checked_links,
        access_feedback=recipe.access_feedback,
        plane_taps_first=recipe.plane_taps_first,
        pin_locality=recipe.pin_locality,
        local_connections=recipe.local_connections,
        power_skeleton=recipe.power_skeleton,
        co_route_power=recipe.co_route_power,
        rails={k: v for k, v in rail_settings(recipe).items() if k != 'engine_options'},
        skip_probe=not recipe.probe,
        coupling_weight=recipe.coupling_weight,
        fanout_distance_multiplier=recipe.fanout_distance_multiplier,
        escape_scale_pct=recipe.escape_scale_pct,
        repair_mode=recipe.repair_mode,
        congestion_feedback=recipe.congestion_feedback,
        inflation_pct=recipe.inflation_pct,
        pin_swaps=recipe.pin_swaps,
        route_demand=recipe.route_demand,
        bin_density=recipe.bin_density,
        bin_target=recipe.bin_target,
        joint_placement=recipe.joint_placement,
        workers=recipe.workers,
        inputs='Authored Python and bundled assets only; no earlier board snapshots or caches',
        planner_artifacts='all' if planner_views else 'final',
        access_diagnostics='full' if recipe.artifacts == 'all' else recipe.access_diagnostics,
        scope='Fresh placement/access/global/probe/finish/fill/check; completion and failures remain explicit',
        compilation={},
        cases=[],
        failures=[],
    )


# ---- Part 6: placement only ----


def place_boards(boards: Sequence[str], seeds: Sequence[int], recipe: Recipe, output: Path | str, *, board_files: bool=False, render: bool=False, cell_copper: bool=False,
                 show: Collection[str]=(), soft_relations: bool=False, moves: int=3_000_000) -> dict:  # fmt: skip
    """Place each board with the recipe's placer settings, as a run's placement stage does, without routing:
    for every seed the placement status, cell report and each declared pin-distance constraint against its
    limit (printed as a table, saved as <output>/<board>/place-check.json); with board_files a placed KiCad
    board <board>-placed-seed-N.kicad_pcb, with render a picture and the pose of every part. Parts a board
    declares as free modules are placed first and the board is built again with them fixed there."""
    recipe = scaled_budgets(resolve_profile(recipe))
    engine.options.set(**engine_settings(recipe))
    engine.options.mark()  # every seed starts from these (start_options)
    output = Path(output).resolve()
    results = {}
    for board in boards:
        out = output / board
        bundle = output / 'bundles' / board
        write_bundle(board, bundle, recipe.build_args or None,
                     transform=lambda data: lowering.prepare_pair_routing(data, recipe.pairs or recipe.critical_first))  # fmt: skip
        jobs = [(recipe, output, board, seed, dict(board_files=board_files, render=render, cell_copper=cell_copper,
                 show=list(show), soft_relations=soft_relations, moves=moves)) for seed in seeds]  # fmt: skip
        if recipe.workers > 1 and len(jobs) > 1:
            context = multiprocessing.get_context('spawn')
            snapshot = engine.options.snapshot()
            with context.Pool(min(recipe.workers, len(jobs)), initializer=init_native_worker,
                              initargs=(4, snapshot)) as pool:  # fmt: skip
                rows = pool.starmap(place_seed, jobs)
        else:
            rows = [place_seed(*job) for job in jobs]
        print('\n'.join(placement_table(rows)), flush=True)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'place-check.json').write_text(json.dumps(rows, indent=1))
        results[board] = rows
    if recipe.summary:
        write_summary(output)
    return results


def place_seed(recipe: Recipe, output: Path, board: str, seed: int, settings: Mapping[str, Any]) -> dict:
    """One placement of `board` with `seed` (see place_boards): {seed, status, failure, rows, clusters}."""
    from pcbdc.check import export_kicad

    out = output / board
    out.mkdir(parents=True, exist_ok=True)
    start_options(recipe, output, board, seed)
    bundle = lowering.free_module_pass(recipe, None, run_policy(recipe), output, board, seed)[0]
    options = lowering.placement_options(bundle)
    engine.options.set(**(options if not settings['soft_relations'] else dict(cells=options['cells'])))
    with open_database(bundle) as db, db.candidate() as c:
        scale = recipe.budget_scale.get('placement', 1)
        placed = c.place_joint(
            seconds=min(3600, 120 * scale), seed=seed, starts=4 if len(db.design['components']) > 100 else 2,
            moves=round(settings['moves'] * scale),
            escape_scale_pct=recipe.escape_scale_pct, halos=lowering.declared_halos(bundle),
            hard_halos=lowering.hard_clearances(recipe, bundle), inflation_pct=recipe.inflation_pct,
            route_demand=recipe.route_demand, bin_density=recipe.bin_density, bin_target=recipe.bin_target,
        )  # fmt: skip
        legal = placed.get('status') == 'native-legalized'
        pads = [(p.x / 1e6, p.y / 1e6) for p in c.pads()]
        cells = (placed.get('joint') or {}).get('cells') or {}
        if cells.get('refusals') or cells.get('owners_without_whole_cell'):
            refused = lowering.explain_refusals(db.design, c.poses(), cells.get('refusals', []))
            print(f'seed {seed} cells: {cells.get("owners_without_whole_cell")} owner placement(s) without the whole '
                  'cell; refused: ' + '; '.join(refused), flush=True)  # fmt: skip
        off = []
        if legal:
            off = lowering.cell_slots(db.design, c.poses())
            text = ', '.join(f'{ref} @ {owner} by {mm} mm' for owner, ref, mm in off)
            print(f'seed {seed} cell slots: ' + ('all members at their slot' if not off else 'OFF SLOT ' + text))
        if settings['cell_copper'] and legal:
            laid = lowering.lay_cell_copper(c, db.design, seed=seed)
            if laid:
                print(f'seed {seed} cell copper: {laid.get("authored")} laid, {laid.get("authored_refused")} refused')
        if settings['render']:
            from pcbdc.views import render as render_view

            render_view(c, out / f'seed-{seed}.png')
            poses = {comp['reference']: [round(p.x / 1e6, 3), round(p.y / 1e6, 3), round(p.angle_udeg / 1e6)]
                     for comp, p in zip(db.design['components'], c.poses())}  # fmt: skip
            (out / f'seed-{seed}-poses.json').write_text(json.dumps(poses, indent=0))
        for i, pad in enumerate(db.design['pads']):
            name = db.design['components'][pad['component']]['reference'] + '.' + pad['number']
            if name in settings['show']:
                print(f'seed {seed} {name} at ({pads[i][0]:.4f}, {pads[i][1]:.4f})', flush=True)
        if settings['board_files'] and legal:
            path = out / f'{board}-placed-seed-{seed}.kicad_pcb'
            export_kicad(c, path)
            print('  ->', path, flush=True)
        failure = '' if legal else lowering.placement_failure(placed, db.design, c.poses())
        # The poses and pad centres (nm) let `pcbdc summary` measure the placement (pcbdc.pressure).
        scene = dict(poses=[p.dictionary() for p in c.poses()], pads=[dict(x=p.x, y=p.y) for p in c.pads()])
        return dict(seed=seed, status=placed.get('status'), failure=failure,
                    rows=pin_distances(db.design, pads), clusters=(placed.get('joint') or {}).get('clusters'),
                    placement=placed, scene=scene, cell_slots_off=[list(o) for o in off])  # fmt: skip


def pin_distances(design: Design, pads: Sequence[Sequence[float]]) -> list:
    """[(id, mm, limit mm, ok)] for the declared pin-distance constraints at these pad positions (mm)."""
    pins = {}
    for i, pad in enumerate(design['pads']):
        pins.setdefault(design['components'][pad['component']]['reference'] + '.' + pad['number'], []).append(i)
    rows = []
    for item in json.loads(design['intent_json']).get('pin_proximity', []):
        mm = min(math.dist(pads[a], pads[b]) for a in pins[item['a']] for b in pins[item['b']])
        rows.append((item['id'], mm, item['maximum_nm'] / 1e6, mm <= item['maximum_nm'] / 1e6))
    return rows


def placement_table(results: Sequence[Mapping[str, Any]]) -> list:
    """Lines of the placement table: one row per constraint with its limit, each seed's distance (* = over the
    limit) and how many seeds pass; then one line per seed with its status."""
    lines = []
    if results and results[0]['rows']:
        lines.append('constraint'.ljust(28) + ' limit ' + ' '.join(f's{r["seed"]:<5}' for r in results) + '  pass')
        for k, row in enumerate(results[0]['rows']):
            cells = [r['rows'][k] for r in results]
            values = ' '.join(f'{c[1]:5.2f}{" " if c[3] else "*"}' for c in cells)
            lines.append(f'{row[0]:<28} {row[2]:5.1f} {values}  {sum(c[3] for c in cells)}/{len(cells)}')
    for r in results:
        clusters = json.dumps(r['clusters'])[:400] if r['clusters'] else ''
        lines.append(f'seed {r["seed"]} {r["status"]} {r["failure"]} clusters {clusters}'.rstrip())
    return lines


# ---- Part 7: command line ----


def main(argv: Sequence[str] | None = None) -> int:
    """`pcbdc run|place|recipes ...` (or python -m pcbdc.flow ...); see --help of each command."""
    parser = argparse.ArgumentParser(prog='pcbdc', description=__doc__.split('\n\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    usage = '%(prog)s BOARD [BOARD ...] [--seeds N ...] [--recipe NAME] [--output DIR] [options]'
    run = commands.add_parser('run', usage=usage, help='compile, place, route and check boards, seed by seed')
    place_ = commands.add_parser('place', usage=usage, help='placement only: distance report, placed KiCad boards')
    for sub in (run, place_):
        sub.add_argument('boards', nargs='+', metavar='BOARD', help='board module or short name of the project')
        sub.add_argument('--seeds', nargs='+', type=int, default=[1, 2, 3] if sub is run else [1])
        sub.add_argument(
            '--recipe', default=DEFAULT_RECIPE, help='built-in (small, dense) or [recipe.NAME] of pcbdc.toml'
        )
        sub.add_argument('--output', type=Path, help='new run directory (default runs/<board>-<recipe>-<time>)')
    place_.add_argument('--board-files', action='store_true', help='write <board>-placed-seed-N.kicad_pcb')
    place_.add_argument('--render', action='store_true', help='write seed-N.png and seed-N-poses.json')
    place_.add_argument('--cell-copper', action='store_true', help="also lay the cells' copper and report refusals")
    place_.add_argument('--show', nargs='*', default=[], metavar='REF.PIN', help='pads whose position to print')
    place_.add_argument('--soft-relations', action='store_true', help='relative_placement not as hard ranges')
    place_.add_argument('--moves', type=int, default=3_000_000, help='annealing moves of the placement')
    recipe_flags(run)
    recipe_flags(place_)
    commands.add_parser('recipes', help='list the recipes and the values they set')
    args = parser.parse_args(argv)
    if args.command == 'recipes':
        table = dict(RECIPES, **project_recipes())
        for name in sorted(table):
            print(f'{name}: ' + ', '.join(f'{k}={v}' for k, v in sorted(recipe_values(name, table).items())))
        return 0
    try:
        recipe = load_recipe(args.recipe, recipe_overrides(args))
        check_targets(args.boards, args.seeds)
    except ValueError as error:
        parser.error(str(error))
    output = args.output or Path('runs') / f'{args.boards[0]}-{args.recipe}-{time.strftime("%Y%m%d-%H%M%S")}'
    if args.command == 'place':
        place_boards(args.boards, args.seeds, recipe, output, board_files=args.board_files, render=args.render,
                     cell_copper=args.cell_copper, show=args.show, soft_relations=args.soft_relations,
                     moves=args.moves)  # fmt: skip
        return 0
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--output' not in argv:
        argv += ['--output', str(output)]
    report = run_boards(args.boards, args.seeds, recipe, output, recipe_name=args.recipe, argv=argv)
    print('\n'.join(summary_lines(report.get('cases', []), color=use_color(sys.stdout))), flush=True)
    bad = report['failures'] or not report['source_unchanged'] or report.get('replay_error')
    return 1 if bad else 0


def check_targets(boards: Sequence[str], seeds: Sequence[int]) -> None:
    """Raise ValueError unless boards are unique simple module names and seeds unique uint64 values."""
    if len(set(seeds)) != len(seeds) or any(s < 0 or s >= 2**64 for s in seeds):
        raise ValueError('Seeds must be unique uint64 values')
    if any(re.fullmatch(r'[A-Za-z_]\w*', b) is None for b in boards):
        raise ValueError('Boards must be simple project module names')
    if len(set(boards)) != len(boards):
        raise ValueError('Boards must be unique')


if __name__ == '__main__':
    # Run through the imported module, so worker processes find run_seed and Recipe as pcbdc.flow names.
    from pcbdc.flow import main as _main

    raise SystemExit(_main())
