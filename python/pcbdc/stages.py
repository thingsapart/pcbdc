# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The reviewable building blocks of a run: checking a state, routing transactions, and the larger pieces the
stages of pcbdc.flow are made of.

Every routing step works on a candidate and ends in a review (`review_iteration`): an independent check of the
result (KiCad, or between stages the engine's exact connectivity) that decides whether the state is accepted. A
stage keeps an accepted state and builds the next step on it; a rejected one is kept for diagnosis only.

    row = review_iteration(candidate, directory, 1, 'fanout', previous=row)
    row = guided_iteration(candidate, directory, 3, row, policy, seed, planner='mst-realize', grid_nm=100_000)

Names a reader needs: `review_iteration`, `guided_iteration`, `checked_links_iteration`, `record_stage`,
`MetricCollector` (compact per-run measurements) and `run_case` (the simple finish behind `pcbdc finish`).

Parts
  1. Reviewing a state: save, review_iteration, native_review
  2. Routing transactions: guided_iteration, access feedback, checked links, reference links
  3. Finishing one placed candidate: run_case
  4. Recording a stage: record_stage, status_line
  5. MetricCollector: compact measurements of one run
  6. Case reports and replay capture: use_color, summary_lines, case_timing, timing_text, package_campaign
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc import engine
from pcbdc.artifacts import candidate_binding, dumps, publish_copy
from pcbdc.project import file_digest
from pcbdc.check import (
    check_kicad,
    compare_connectivity,
    export_kicad,
    fill_dependent_nets,
    partition_index,
    physical_acceptance,
    plane_feedback,
    preserve_connectivity,
)
from pcbdc.compiler import atomic_write

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.compiler import Design
    from pcbdc.engine import Candidate, Database

# ---- Part 1: reviewing a state ----


def save(path: Path | str, data: Any) -> None:
    # Lean runs write compact rows (artifacts.dumps); other levels unchanged.
    atomic_write(Path(path), dumps(data).encode())


def planner_summary(data: Report) -> Report:
    """Keep planning outcomes/choices; geometry is regenerated from the recipe."""
    if data.get('diagnostic_detail') == 'summary':
        return data
    keys = ('iteration', 'selection', 'conflicting_task_pairs', 'missing_branches')
    return dict(
        report=data['report'],
        diagnostic_detail='summary',
        iterations=[
            {k: s[k] for k in keys if k in s}
            for s in data['coordination'].get('iteration_summaries', data['coordination']['iterations'])
        ],
    )


def review_iteration(
    candidate: Candidate,
    directory: Path,
    sequence: int,
    stage: str,
    *,
    previous: Report | None = None,
    guides: Mapping[str, Any] | None = None,
    operation: Report | None = None,
    require_progress: bool = False,
    artifacts: str = 'full',
    reject_unchanged: bool = True,
    reuse_checked: bool = False,
    checker: str = 'kicad',
) -> Report:
    """artifacts='check-only' still runs the independent KiCad check (stage
    acceptance needs its groups) but skips PNGs. Accepted checked artifacts stay available for exact final
    publication; rejected PCB/project files are removed. reuse_checked=True
    requests conservative reuse of an identical accepted artifact in this process.
    A progress-required attempt with identical bound physical state can only be
    rejected. It receives no new check/certificate; the checked parent survives.
    Set reject_unchanged=False for diagnostic rechecks and paired benchmarks.
    """
    from pcbdc.views import render_iteration  # Pillow is loaded only when a stage renders

    started = time.perf_counter()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    name = candidate.database.design['name']
    stem = directory / f'{name}-routing-{sequence:04d}-{stage}'
    candidate.save(stem.with_suffix('.pcst'))
    row = dict(
        stage=stage,
        sequence=sequence,
        physical_digest=candidate.report()['physical_digest'],
        native=candidate.report()['routing'],
        binding=candidate_binding(candidate),
        operation=operation or {},
        checkpoint=str(stem.with_suffix('.pcst')),
    )
    if (
        reject_unchanged
        and require_progress
        and previous
        and previous.get('accepted')
        and not row['operation'].get('error')
        and row['physical_digest'] == previous.get('physical_digest')
        and row['binding'] == previous.get('binding')
        and previous.get('check', {}).get('physical_digest') == row['physical_digest']
        and previous['check'].get('board_sha256')
    ):
        row.update(
            accepted=False,
            checked_progress=False,
            require_progress=True,
            selection_reasons=['unchanged-physical-state', 'no-checked-open-reduction'],
            review_skipped='unchanged progress-required attempt; no new independent check',
            unchanged_from=dict(
                checkpoint=previous['checkpoint'],
                physical_digest=previous['physical_digest'],
                board_sha256=previous['check']['board_sha256'],
                missing_connection_records=previous['check']['missing_connection_records'],
            ),
        )
        # Keep a clearly provisional rejected view, never relabel parent checks
        # as a new board certificate. The retained parent remains authoritative.
        row['render'] = (
            render_iteration(candidate, directory, sequence, stage + '-unchanged-rejected', guides=guides)
            if artifacts == 'full'
            else dict(render_s=0, pngs=[], skipped='unchanged attempt')
        )
        row.update(artifacts=artifacts, review_s=time.perf_counter() - started)
        save(stem.with_suffix('.iteration.json'), row)
        return row
    if checker == 'native':
        return native_review(
            candidate,
            row,
            stem,
            previous=previous,
            require_progress=require_progress,
            artifacts=artifacts,
            started=started,
        )
    checked = None
    try:
        if reuse_checked and not require_progress and not row['operation'].get('error'):
            from pcbdc.check import reuse

            checked, provenance = reuse(candidate, previous, stem)
            row['review_reused_from' if checked else 'review_reuse_fallback'] = provenance
        if checked is None:
            exported = export_kicad(candidate, stem.with_suffix('.kicad_pcb'))
            checked = check_kicad(stem.with_suffix('.kicad_pcb'))
            row['export_s'] = exported['export_s']
        else:
            row['export_s'] = 0
        row['check'] = checked
        native = row['native'].get('connectivity')
        expected = {i: p['net'] for i, p in enumerate(candidate.database.design['pads']) if p['net'] >= 0}
        partition_index(checked['connectivity'], expected)
        agreement = (
            compare_connectivity(
                native,
                checked['connectivity'],
                fill_dependent_nets(candidate.database.design, checked['connectivity']),
                expected,
            )
            if native
            else dict(agree=True, scope='placement only; no native routing claim')
        )
        physical = physical_acceptance(candidate, checked)
        feedback = plane_feedback(candidate, checked, stem.with_suffix('.kicad_pcb'))
        valid = physical['ok'] and agreement['agree'] and checked['planes_verified']
        preservation = (
            preserve_connectivity(previous['check']['connectivity'], checked['connectivity'])
            if previous
            else dict(preserved=True, scope='initial checked partitions')
        )
        no_open_regression = (
            previous is None or checked['missing_connection_records'] <= previous['check']['missing_connection_records']
        )
        checked_progress = (
            previous is None or checked['missing_connection_records'] < previous['check']['missing_connection_records']
        )
        progress_ok = not require_progress or checked_progress
        cleanups = [
            row['operation'][key]
            for key in ('cleanup', 'cleanup_before_plan', 'cleanup_after_route', 'cleanup_after_polish')
            if key in row['operation']
        ]
        final_cleanup = any(c.get('final_cleanup') for c in cleanups)
        dangling = sum(
            v['type'] in ('track_dangling', 'via_dangling')
            for v in json.loads(Path(checked['raw_report']).read_text()).get('violations', [])
        )
        cleanup_complete = not final_cleanup or dangling == 0
        before_requirements = (previous or {}).get('check', {}).get('requirements', []) if cleanups else []
        after_requirements = {r['id']: r['status'] for r in checked.get('requirements', [])}
        regressed = [
            r['id']
            for r in before_requirements
            if r['cls'] == 'hard' and r['status'] == 'pass' and after_requirements.get(r['id']) != 'pass'
        ]
        accepted = (
            valid
            and preservation['preserved']
            and no_open_regression
            and progress_ok
            and cleanup_complete
            and not regressed
            and not row['operation'].get('error')
        )
        row.update(
            check=checked,
            agreement=agreement,
            physical=physical,
            feedback=feedback,
            dangling_copper=dangling,
            cleanup_complete=cleanup_complete,
            regressed_requirements=regressed,
            preservation=preservation,
            no_open_regression=no_open_regression,
            checked_progress=checked_progress,
            require_progress=require_progress,
            accepted=accepted,
            selection_reasons=[
                reason
                for ok, reason in (
                    (physical['ok'], 'independent-physical-finding'),
                    (agreement['agree'], 'native-vs-KiCad-disagreement'),
                    (preservation['preserved'], 'checked-partition-regression'),
                    (no_open_regression, 'checked-open-regression'),
                    (progress_ok, 'no-checked-open-reduction'),
                    (cleanup_complete, 'dangling-copper-remains'),
                    (not regressed, 'hard-requirement-regression'),
                    (not row['operation'].get('error'), 'operation-failed'),
                )
                if not ok
            ],
        )
    except Exception as error:
        row.update(accepted=False, error=dict(type=type(error).__name__, message=str(error)))
    if artifacts == 'full':
        row['render'] = render_iteration(
            candidate,
            directory,
            sequence,
            stage + ('-accepted' if row['accepted'] else '-rejected'),
            checked=checked,
            guides=guides,
        )
    else:
        row['render'] = dict(render_s=0, pngs=[], skipped='check-only intermediate stage')
        if not row['accepted']:
            for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_prl'):
                stem.with_suffix(suffix).unlink(missing_ok=True)
    if row['accepted']:
        from pcbdc.check import seal

        seal(candidate, row)
    row['artifacts'] = artifacts
    row['review_s'] = time.perf_counter() - started
    save(stem.with_suffix('.iteration.json'), row)
    return row


def native_groups(connectivity: Mapping[str, Any] | None) -> list[set[int]]:
    return [set(g['pads']) for g in (connectivity or {}).get('groups', [])]


def native_review(
    candidate: Candidate,
    row: Report,
    stem: Path,
    *,
    previous: Report | None,
    require_progress: bool,
    artifacts: str,
    started: float,
) -> Report:
    """W5 inner loop: accept on native exact connectivity plus the raster plane
    estimate, with no KiCad export. Provisional by construction: the campaign
    must run one real KiCad review before anything is published or protected."""
    from pcbdc.views import render_iteration  # Pillow is loaded only when a stage renders

    native = row['native']
    connectivity = native.get('connectivity') or {}
    verified = (
        bool(connectivity.get('verified'))
        and native.get('unresolved_pads', -1) >= 0
        and not native.get('status', '').startswith('stale')
    )
    try:
        planes = candidate.plane_islands()
    except Exception as error:
        planes = dict(error=str(error), planes=[])
    plane_missing = sum(p.get('isolated_terminals', 0) for p in planes.get('planes', []))
    signal_missing = native.get('native_signal_unresolved_pads', native.get('unresolved_pads', -1))
    missing = (max(0, signal_missing) + plane_missing) if verified else None
    checked = dict(
        status='native-provisional',
        checker='native',
        missing_connection_records=missing,
        physical_errors=0,
        warnings=0,
        connectivity=connectivity,
        planes_verified=False,
        plane_islands=planes,
        board_sha256=None,
        raw_report=None,
        requirements=[],
        blocking_requirements=[],
        independent_rule_findings=[],
        scope='native exact copper audit plus raster plane estimate; no KiCad DRC or fill',
    )
    previous_missing = (previous or {}).get('check', {}).get('missing_connection_records')
    preserved = True
    split = []
    if previous and previous.get('check', {}).get('checker') == 'native':
        new_groups = native_groups(connectivity)
        for group in native_groups(previous['check'].get('connectivity')):
            if len(group) > 1 and not any(group <= g for g in new_groups):
                preserved = False
                split.append(sorted(group))
    no_regression = previous_missing is None or (missing is not None and missing <= previous_missing)
    progress = previous_missing is None or (missing is not None and missing < previous_missing)
    # Native states are provisional: a stage that splits an earlier native group but still lowers the
    # open count keeps its progress (the split pads are counted in `missing` and repaired later);
    # the strict partition gate applies to KiCad-checked states in review_iteration.
    accepted = (
        verified
        and missing is not None
        and (preserved or progress)
        and no_regression
        and (progress or not require_progress)
        and not row['operation'].get('error')
    )
    row.update(
        check=checked,
        agreement=dict(agree=True, scope='native only'),
        physical=dict(ok=True, scope='exact kernel commit; no independent DRC'),
        feedback=dict(pairs=[], scope='no KiCad fill feedback in native mode'),
        dangling_copper=None,
        cleanup_complete=True,
        regressed_requirements=[],
        preservation=dict(
            preserved=preserved,
            split_groups=split[:50],
            scope='native terminal groups; splits tolerated when opens still fall',
        ),
        no_open_regression=no_regression,
        checked_progress=progress,
        require_progress=require_progress,
        accepted=accepted,
        selection_reasons=[
            r
            for ok, r in (
                (verified, 'native-connectivity-unverified'),
                (preserved or progress, 'native-partition-regression'),
                (no_regression, 'native-open-regression'),
                (progress or not require_progress, 'no-native-open-reduction'),
                (not row['operation'].get('error'), 'operation-failed'),
            )
            if not ok
        ],
    )
    row['render'] = (
        render_iteration(
            candidate,
            stem.parent,
            row['sequence'],
            row['stage'] + ('-accepted' if accepted else '-rejected'),
            guides=None,
        )
        if artifacts == 'full'
        else dict(render_s=0, pngs=[], skipped='native inner loop')
    )
    row.update(artifacts=artifacts, review_s=time.perf_counter() - started)
    save(stem.with_suffix('.iteration.json'), row)
    return row


# ---- Part 2: routing transactions ----


def polish_and_clean(candidate: Candidate, operation: Report) -> None:
    """The polish pass, when the run asks for it, and the final cleanup of what it leaves; both reports go into
    `operation`: polish redraws runs that the first cleanup left without loose ends, and some then have one, mostly
    the end of a pad's escape. Not while partner nets are held back (option pair_defer): polish has just laid their
    tracks, which touch no pad before flow.route_pair_ends has run, and a cleanup would take them for unused copper."""
    if not engine.options.enabled('polish'):
        return
    operation['polish'] = candidate.polish_copper()
    if not engine.options.get('pair_defer'):
        operation['cleanup_after_polish'] = candidate.cleanup_copper()


def guided_iteration(
    candidate: Candidate,
    directory: Path,
    sequence: int,
    previous: Report,
    policy: Mapping[str, Any],
    seed: int,
    *,
    grid_nm: int = 200000,
    stage: str = 'guided-residual',
    negotiated: bool = False,
    access_feedback: bool = False,
    promote_feedback: bool = False,
    artifacts: str = 'full',
    all_diagnostics: bool = False,
    planner: str | None = None,
    checker: str = 'kicad',
) -> Report:
    """One global residual plan and existing exact realization/check transaction."""
    from pcbdc.views import render_channels, render_coordinated

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    retained = bool(candidate.report()['routing'].get('routing_state_digest'))
    operation = dict(seed=seed, input_physical_digest=previous['physical_digest'], budget=policy['finish'])
    guides = None
    try:
        if retained and previous.get('check', {}).get('board_sha256'):
            operation['repair_contract'] = candidate.protect_checked_connectivity(
                previous['check']['connectivity'],
                physical_digest=previous['physical_digest'],
                board_sha256=previous['check']['board_sha256'],
            )
        if retained and policy.get('copper_cleanup') == 'boundaries':
            operation['cleanup_before_plan'] = candidate.cleanup_copper(final=False)
        # planner override (W4 'mst-realize'): negotiated MST plan published as exact allocations.
        realize = planner is not None and planner.startswith('mst')
        if planner is None:
            planner = (
                ('negotiated-repair' if retained else 'negotiated')
                if negotiated
                else ('coordinated-repair' if retained else 'coordinated')
            )
        options = dict(
            policy['global'],
            planner=planner,
            grid_nm=grid_nm,
            seed=seed,
            diagnostics='full' if (all_diagnostics or realize) else 'final' if artifacts == 'full' else 'summary',
        )
        t = time.perf_counter()
        try:
            operation['global_report'] = candidate.global_plan(**options, cache_directory=directory / 'resources')
        finally:
            operation.update(global_call_s=time.perf_counter() - t, global_budget=options)
        guides = candidate.global_guides(summary=options['diagnostics'] == 'summary')
        if realize:
            save(
                directory / 'plan-summary.json',
                dict(
                    report=guides.get('report'),
                    connections=guides.get('connections', []),
                    plane_taps=len(guides.get('plane_taps', [])),
                    guide_segments=len(guides.get('guides', [])),
                ),
            )
        else:
            save(
                directory / ('allocation.json' if all_diagnostics else 'allocation-summary.json'),
                guides if all_diagnostics else planner_summary(guides),
            )
        candidate.save(directory / 'planned-seed.pcst')
        if artifacts == 'full' and not realize:
            diagnostic_started = time.perf_counter()
            render_coordinated(candidate, guides, directory / 'allocation', final_only=not all_diagnostics)
            render_channels(candidate, guides, directory / 'channels', copper=candidate.copper())
            export_kicad(
                candidate, directory / (candidate.database.design['name'] + '-global.kicad_pcb'), global_guides=guides
            )
            operation['diagnostic_s'] = time.perf_counter() - diagnostic_started
        t = time.perf_counter()
        try:
            operation['native'] = candidate.route(
                **policy['finish'], seed=seed, guided=True, repair=True, fresh=not retained
            )
        finally:
            operation['native_call_s'] = time.perf_counter() - t
        # W4 incremental rounds: re-plan only what is still open, with the
        # realized copper as a resource owner, then realize again.
        rounds = int(policy.get('negotiated_rounds', 1)) if realize else 1

        def still_open(native, cand):
            left = native.get('native_signal_unresolved_pads', -1)
            if left < 0:
                return -1
            try:
                planes = cand.plane_islands()
                left += sum(p.get('isolated_terminals', 0) for p in planes.get('planes', []))
            except Exception:
                pass
            return left

        def plan_summary(report):
            return dict(
                termination=report.get('termination'),
                conflicts=report.get('conflicting_centerline_resources'),
                unplanned=report.get('unplanned_connections'),
                allocations=report.get('exact_allocations'),
                seconds=(report.get('timing_s') or {}).get('total'),
            )

        # Rounds work on forks; the best state is reviewed. A round that finds
        # nothing new tries eviction: a diagnostic plan that may cross other
        # nets' copper names the blockers, their copper is ripped, and the
        # stragglers are re-planned together with them.
        best = candidate
        # Replans after round 1 are incremental. Tried at 50 um (runs/e9): no
        # extra closure on core or audio, and 40-50 s of resource painting per
        # round on core, so they keep the board's plan grid.
        fine = dict(options)
        for round_ in range(1, rounds):
            left = still_open(operation['native'], best)
            if left <= 0:
                break
            t = time.perf_counter()
            record = dict(round=round_, signal_unresolved_before=left)
            try:
                trial = best.fork()
                replan = trial.global_plan(**fine, cache_directory=directory / 'resources')
                again = trial.route(**policy['finish'], seed=seed, guided=True, repair=True)
                after = still_open(again, trial)
            except Exception as error:
                # A failing round must not discard the best state so far.
                record.update(
                    error=dict(type=type(error).__name__, message=str(error)), seconds=time.perf_counter() - t
                )
                operation.setdefault('rounds', []).append(record)
                break
            record.update(
                plan=plan_summary(replan),
                realized=again.get('detailed', {}).get('allocated_branches_realized'),
                rejected=again.get('detailed', {}).get('allocated_branches_failed'),
                signal_unresolved_after=after,
            )
            improved = after >= 0 and after < left
            if improved:
                best = trial
                operation['native'] = again
            else:
                evict = best.fork()
                diagnostic = evict.global_plan(
                    **dict(options, planner='mst-evict'), cache_directory=directory / 'resources'
                )
                nets = list(diagnostic.get('evicted_nets', []))
                record['eviction'] = dict(plan=plan_summary(diagnostic), evicted_nets=nets)
                if nets:
                    # Rip, replan, route; if the straggler's branch is then
                    # rejected on a specific net's copper, rip that net too
                    # (at most two extra rips) before giving up on the round.
                    ripped = set(nets)
                    attempts = []
                    for attempt in range(3):
                        try:
                            rip = evict.rip_nets(nets)
                            replan2 = evict.global_plan(**fine, cache_directory=directory / 'resources')
                            again2 = evict.route(**policy['finish'], seed=seed, guided=True, repair=True)
                            after2 = still_open(again2, evict)
                        except Exception as error:
                            attempts.append(
                                dict(ripped=sorted(nets), error=dict(type=type(error).__name__, message=str(error)))
                            )
                            break
                        rejections = (again2.get('detailed') or {}).get('allocation_rejections') or []
                        attempts.append(
                            dict(
                                ripped=sorted(nets),
                                removed_copper=rip.get('removed_copper'),
                                plan_after=plan_summary(replan2),
                                realized=(again2.get('detailed') or {}).get('allocated_branches_realized'),
                                rejected=(again2.get('detailed') or {}).get('allocated_branches_failed'),
                                rejections=rejections[:16],
                                signal_unresolved_after=after2,
                            )
                        )
                        if after2 >= 0 and after2 < left:
                            best = evict
                            operation['native'] = again2
                            improved = True
                            break
                        blockers = sorted(
                            {
                                r['blocking_net']
                                for r in rejections
                                if r.get('kind') == 'copper'
                                and r.get('blocking_net') is not None
                                and r['blocking_net'] != r['net']
                                and r['blocking_net'] not in ripped
                            }
                        )
                        if not blockers:
                            break
                        nets = blockers
                        ripped.update(blockers)
                    record['eviction'].update(
                        attempts=attempts,
                        removed_copper=sum(a.get('removed_copper') or 0 for a in attempts),
                        plan_after=attempts[-1].get('plan_after'),
                        realized=attempts[-1].get('realized'),
                        rejected=attempts[-1].get('rejected'),
                        signal_unresolved_after=attempts[-1].get('signal_unresolved_after'),
                        evicted_nets=sorted(ripped),
                    )
            record['seconds'] = time.perf_counter() - t
            operation.setdefault('rounds', []).append(record)
            if not improved:
                break
        candidate = best
        if policy.get('copper_cleanup') == 'boundaries':
            operation['cleanup_after_route'] = candidate.cleanup_copper()
            polish_and_clean(candidate, operation)
    except Exception as error:
        operation['error'] = dict(type=type(error).__name__, message=str(error))
    if guides and guides.get('diagnostic_detail') == 'summary':
        guides = None
    cleanup_progress = any(
        operation.get(k, {}).get('status') == 'cleaned' for k in ('cleanup_before_plan', 'cleanup_after_route')
    )
    row = review_iteration(
        candidate,
        directory,
        sequence,
        stage,
        previous=previous,
        guides=guides,
        operation=operation,
        require_progress=not cleanup_progress,
        artifacts=artifacts,
        checker=checker,
    )
    if access_feedback:
        # Package transactions need an independent certificate for their exact
        # source. Check the ordinary route first, then operate on a private fork.
        baseline = row if row['accepted'] else previous
        failures = operation.get('native', {}).get('detailed', {}).get('failures', [])
        pads = list(dict.fromkeys(f['pad'] for f in failures))[:64]
        if pads:
            repair = access_feedback_iteration(
                candidate.database,
                directory / 'access-feedback',
                sequence + 100,
                baseline,
                policy,
                seed,
                pads,
                negotiated=negotiated,
            )
            repair['controller_promoted'] = bool(repair.get('accepted') and promote_feedback)
            repair['retained_as_alternative'] = bool(repair.get('accepted') and not promote_feedback)
            save(directory / 'access-feedback/report.json', repair)
            row['access_feedback'] = repair
            save(Path(row['checkpoint']).with_suffix('.iteration.json'), row)
            if repair.get('accepted') and promote_feedback:
                result = repair['retained']
                result['access_feedback_source_iteration'] = row['checkpoint']
                save(Path(result['checkpoint']).with_suffix('.iteration.json'), result)
                return result
    return row


def access_feedback_iteration(
    database: Database,
    directory: Path,
    sequence: int,
    previous: Report,
    policy: Mapping[str, Any],
    seed: int,
    failed_pads: Iterable[int],
    *,
    negotiated: bool = True,
) -> Report:
    """One checked local replacement and bounded guided retry; source is immutable."""
    from pcbdc.engine import NativeError

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    result = dict(
        kind='checked-guided-access-feedback',
        failed_pads=failed_pads,
        source_checkpoint=previous['checkpoint'],
        accepted=False,
        iterations=[],
    )
    with database.candidate(previous['checkpoint']) as trial:
        trial.protect_checked_connectivity(
            previous['check']['connectivity'],
            physical_digest=previous['physical_digest'],
            board_sha256=previous['check']['board_sha256'],
        )
        before = trial.report()
        trial.save(directory / 'source.pcst')
        started = time.perf_counter()
        try:
            proposal = trial.package_access_feedback(failed_pads, seconds=policy['feedback']['seconds'], nodes=32)
        except NativeError as error:
            proposal = dict(
                geometry_committed=False,
                status='native-rejection',
                error=dict(type=type(error).__name__, message=str(error)),
            )
        result['proposal_call_s'] = time.perf_counter() - started
        if not proposal['geometry_committed']:
            if trial.report() != before:
                raise ValueError('Rejected access feedback changed source state')
            trial.save(directory / 'rejected.pcst')
            if (directory / 'source.pcst').read_bytes() != (directory / 'rejected.pcst').read_bytes():
                raise ValueError('Rejected access feedback did not roll back byte exactly')
            result['rollback_byte_exact'] = True
        canonical = directory / 'proposal.json.gz'
        with gzip.open(canonical, 'wt', encoding='utf-8') as stream:
            json.dump(proposal, stream, separators=(',', ':'), allow_nan=False)
        operation = dict(
            proposal={k: v for k, v in proposal.items() if k != 'diagnosis'},
            canonical_proposal=str(canonical),
            proposal_sha256=file_digest(canonical),
            native_call_s=result['proposal_call_s'],
        )
        if not proposal['geometry_committed']:
            operation['error'] = dict(type='AccessReplacementRejected', message=proposal['status'])
        checked = review_iteration(
            trial, directory / 'proposal', sequence, 'guided-access-replacement', previous=previous, operation=operation
        )
        checked['published_pngs'] = publish_png_sequence(checked, directory / 'png')
        save(Path(checked['checkpoint']).with_suffix('.iteration.json'), checked)
        result['iterations'].append(checked)
        if checked['accepted']:
            budget = dict(policy, finish=policy['feedback'])
            routed = guided_iteration(
                trial,
                directory / 'retry',
                sequence + 1,
                checked,
                budget,
                seed,
                stage='guided-access-retry',
                negotiated=negotiated,
                access_feedback=False,
            )
            routed['published_pngs'] = publish_png_sequence(routed, directory / 'png')
            save(Path(routed['checkpoint']).with_suffix('.iteration.json'), routed)
            result['iterations'].append(routed)
            if (
                routed['accepted']
                and routed['check']['missing_connection_records'] < previous['check']['missing_connection_records']
            ):
                result.update(accepted=True, retained=routed)
        result['proposal_status'] = proposal['status']
    save(directory / 'report.json', result)
    return result


def publish_png_sequence(row: Mapping[str, Any], directory: Path) -> list[Report]:
    """Publish only checked-view PNGs; their scene/provenance stays in the run."""
    import hashlib

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    result = []
    for source in row['render']['pngs']:
        source = Path(source)
        target = directory / source.name
        publish_copy(source, target)
        result.append(
            dict(
                png=str(target),
                sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
                source=str(source),
                physical_digest=row['physical_digest'],
                board_sha256=row.get('check', {}).get('board_sha256'),
            )
        )
    return result


def checked_links_iteration(
    candidate: Candidate,
    directory: Path,
    sequence: int,
    previous: Report,
    policy: Mapping[str, Any],
    seed: int,
    *,
    reverse: bool = False,
) -> Report:
    """Feed all checked split nets to the native component repair in one call.

    Global-guided finishing has already run. This residual fallback uses exact
    checked groups and leaves all search/geometry in the native process.
    """
    from collections import defaultdict

    groups = defaultdict(list)
    for group in previous['check']['connectivity']['groups']:
        groups[group['net']].append(group['pads'])
    pairs = []
    for net, parts in sorted(groups.items()):
        parts = sorted(parts, key=lambda p: (len(p), p))
        for part in parts[:-1]:
            pair = (part[0], parts[-1][0])
            pairs.append(pair[::-1] if reverse else pair)
    budget = dict(policy.get('checked_links', dict(seconds=5, expansions=2000000, predicates=20000000, grid_nm=100000)))
    operation = dict(
        requested_pairs=pairs, reverse=reverse, budget=budget, input_physical_digest=previous['physical_digest']
    )
    try:
        operation['repair_contract'] = candidate.protect_checked_connectivity(
            previous['check']['connectivity'],
            physical_digest=previous['physical_digest'],
            board_sha256=previous['check']['board_sha256'],
        )
        if pairs:
            t = time.perf_counter()
            try:
                operation['native'] = candidate.repair_links(
                    pairs, physical_digest=previous['physical_digest'], **budget, seed=seed
                )
            finally:
                operation['native_call_s'] = time.perf_counter() - t
        operation['cleanup'] = candidate.cleanup_copper()
        polish_and_clean(candidate, operation)
    except Exception as error:
        operation['error'] = dict(type=type(error).__name__, message=str(error))
    return review_iteration(
        candidate, directory, sequence, 'checked-links', previous=previous, operation=operation, require_progress=True
    )


def reference_repair_iteration(
    candidate: Candidate,
    directory: Path,
    sequence: int,
    previous: Report,
    reference: Mapping[str, Any],
    policy: Mapping[str, Any],
    seed: int,
    *,
    reverse: bool = False,
) -> Report:
    """Request missing reference connections; only current geometry is certified.

    Reference groups are electrical goals across a placement change, never a
    certificate that their old copper or filled planes exist in this candidate.
    The native bounded repair is a diagnostic/control alongside guided routing.
    """
    expected = {i: p['net'] for i, p in enumerate(candidate.database.design['pads']) if p['net'] >= 0}
    current = partition_index(previous['check']['connectivity'], expected)
    partition_index(reference['check']['connectivity'], expected)
    pads = candidate.pads()
    pairs = []
    goals = []
    for group in reference['check']['connectivity']['groups']:
        parts = {}
        for p in group['pads']:
            parts.setdefault(current[p], []).append(p)
        if len(parts) < 2:
            continue
        parts = sorted(parts.values(), key=lambda p: (-len(p), p))
        joined = list(parts.pop(0))
        bridges = []
        while parts:
            _, a, b, index = min(
                (abs(pads[a].x - pads[b].x) + abs(pads[a].y - pads[b].y), a, b, i)
                for i, part in enumerate(parts)
                for a in joined
                for b in part
            )
            pair = (b, a) if reverse else (a, b)
            pairs.append(pair)
            bridges.append(pair)
            joined.extend(parts.pop(index))
        goals.append(dict(net=group['net'], reference_pads=group['pads'], requested_bridges=bridges))
    operation = dict(
        seed=seed,
        reverse=reverse,
        input_physical_digest=previous['physical_digest'],
        reference_board_sha256=reference['check']['board_sha256'],
        reference_role='electrical goals only; not a current copper certificate',
        goals=goals,
        requested_pairs=pairs,
        budget=policy['feedback'],
    )
    try:
        operation['repair_contract'] = candidate.protect_checked_connectivity(
            previous['check']['connectivity'],
            physical_digest=previous['physical_digest'],
            board_sha256=previous['check']['board_sha256'],
        )
        if pairs:
            started = time.perf_counter()
            try:
                operation['native'] = candidate.repair_links(
                    pairs, physical_digest=previous['physical_digest'], **policy['feedback'], seed=seed
                )
            finally:
                operation['native_call_s'] = time.perf_counter() - started
    except Exception as error:
        operation['error'] = dict(type=type(error).__name__, message=str(error))
    return review_iteration(
        candidate, directory, sequence, 'reference-links', previous=previous, operation=operation, require_progress=True
    )


# ---- Part 3: finishing one placed candidate (pcbdc finish) ----


def run_case(placement: Candidate, directory: Path | str, policy: Mapping[str, Any], seed: int) -> Report:
    """Serial probe, deeper finishing, and fill-feedback repairs of one pose."""
    from pcbdc.views import render_global  # Pillow is loaded only when a stage renders

    started = time.perf_counter()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    name = placement.database.design['name']
    result = dict(
        board=name, seed=seed, policy=policy, binding=candidate_binding(placement), iterations=[], ranking_enabled=False
    )
    explicit = any(n.get('require_explicit_copper') for n in placement.database.design['nets'])
    operation = {}
    if explicit and not placement.copper():
        t = time.perf_counter()
        budget = dict(policy.get('backbone', policy['finish']))
        operation.update(route=placement.route(**budget, seed=seed, backbone_only=True), call_s=time.perf_counter() - t)
    initial = review_iteration(
        placement, directory, 1, 'explicit-backbone' if explicit else 'placement', operation=operation
    )
    if explicit:
        proof = initial.get('check', {}).get('connectivity', {}).get('explicit_copper', [])
        result['backbone_proved'] = bool(proof) and all(p['status'] == 'pass' for p in proof)
        if not result['backbone_proved']:
            result.update(outcome='explicit-backbone-incomplete', case_wall_s=time.perf_counter() - started)
            result['iterations'].append(initial)
            save(directory / 'case.json', result)
            return result
        placement.protect_checked_connectivity(
            initial['check']['connectivity'],
            physical_digest=initial['physical_digest'],
            board_sha256=initial['check']['board_sha256'],
        )
    result['iterations'].append(initial)
    if not initial['accepted']:
        result.update(outcome='placement-check-failed', case_wall_s=time.perf_counter() - started)
        save(directory / 'case.json', result)
        return result
    t = time.perf_counter()
    global_report = placement.global_plan(**policy['global'], seed=seed, cache_directory=directory / 'resources')
    result['global_call_s'] = time.perf_counter() - t
    result['global'] = global_report
    guides = placement.global_guides()
    save(directory / f'{name}-global-0001.guides.json', guides)
    placement.save(directory / f'{name}-global-0001.pcst')
    export = export_kicad(placement, directory / f'{name}-global-0001.kicad_pcb', global_guides=guides)
    result['global_checkpoint'] = dict(
        export_s=export['export_s'],
        render=render_global(placement, guides, directory / f'{name}-global-0001-native.png'),
    )
    retained = placement.fork()
    previous = initial
    try:
        for sequence, stage in ((2, 'probe'), (3, 'finish')):
            with retained.fork() as candidate:
                t = time.perf_counter()
                operation = dict(budget=policy[stage], input_physical_digest=retained.report()['physical_digest'])
                try:
                    if (
                        stage == 'finish'
                        and previous.get('native', {}).get('routing_state_digest')
                        and hasattr(candidate.lib, 'pcbdc_set_repair_contract')
                    ):
                        operation['repair_contract'] = candidate.protect_checked_connectivity(
                            previous['check']['connectivity'],
                            physical_digest=previous['physical_digest'],
                            board_sha256=previous['check']['board_sha256'],
                        )
                    operation['native'] = candidate.route(
                        **policy[stage], seed=seed, guided=True, repair=stage == 'finish'
                    )
                except Exception as error:
                    operation['error'] = dict(type=type(error).__name__, message=str(error))
                operation['call_s'] = time.perf_counter() - t
                row = review_iteration(
                    candidate, directory, sequence, stage, previous=previous, guides=guides, operation=operation
                )
                result['iterations'].append(row)
                save(directory / 'progress.json', result)
                if row['accepted']:
                    retained.close()
                    retained = candidate.fork()
                    previous = row
        for attempt in range(policy['feedback_rounds']):
            feedback = previous['feedback']
            if not feedback['pairs']:
                break
            with retained.fork() as candidate:
                t = time.perf_counter()
                native = candidate.repair_links(
                    feedback['pairs'], physical_digest=feedback['physical_digest'], **policy['feedback'], seed=seed
                )
                operation = dict(
                    call_s=time.perf_counter() - t,
                    budget=policy['feedback'],
                    native=native,
                    feedback_board_sha256=feedback['board_sha256'],
                    requested_pairs=feedback['pairs'],
                    input_physical_digest=feedback['physical_digest'],
                )
                old_missing = previous['check']['missing_connection_records']
                row = review_iteration(
                    candidate,
                    directory,
                    4 + attempt,
                    'zone-feedback',
                    previous=previous,
                    guides=guides,
                    operation=operation,
                )
                result['iterations'].append(row)
                if row['accepted']:
                    retained.close()
                    retained = candidate.fork()
                    previous = row
                if not row['accepted'] or row['check']['missing_connection_records'] >= old_missing:
                    break
        retained.save(directory / f'{name}-retained.pcst')
        operational = all(
            any(
                r['stage'] == stage
                and r.get('check')
                and r.get('agreement', {}).get('agree')
                and r.get('physical', {}).get('ok')
                and not r['operation'].get('error')
                and not r.get('error')
                for r in result['iterations']
            )
            for stage in ('probe', 'finish')
        )
        result.update(
            outcome=previous['check']['status'],
            retained_checkpoint=previous['checkpoint'],
            detailed_operational=operational,
            retained_sequence=previous['sequence'],
            retained_board_sha256=previous['check']['board_sha256'],
            missing_connection_records=previous['check']['missing_connection_records'],
            physical_errors=previous['check']['physical_errors'],
            retained_physical=previous['physical'],
            requirements=previous['check']['requirements'],
            blocking_requirements=previous['check']['blocking_requirements'],
            rule_findings=previous['check']['independent_rule_findings'],
            case_wall_s=time.perf_counter() - started,
        )
    finally:
        retained.close()
    save(directory / 'case.json', result)
    return result


# ---- Part 4: recording a stage ----


def record_stage(
    candidate: Candidate,
    directory: Path,
    sequence: int,
    stage: str,
    *,
    previous: Report | None = None,
    operation: Report | None = None,
    artifacts: str,
    checker: str,
) -> Report:
    """review_iteration for a run stage, then its PNGs published beside the stage directory, the row saved
    next to its checkpoint and one status line printed. Returns the row."""
    row = review_iteration(
        candidate,
        directory,
        sequence,
        stage,
        previous=previous,
        operation=operation,
        artifacts=artifacts,
        checker=checker,
    )
    row['published_pngs'] = publish_png_sequence(row, Path(directory).parent / 'png')
    save(Path(row['checkpoint']).with_suffix('.iteration.json'), row)
    status_line(stage, row)
    return row


def status_line(stage: str, row: Mapping[str, Any]) -> None:
    """Print one compact progress line for a stage; the detail stays in the iteration report. Next is
    Nothing once a check found zero opens."""
    if row.get('accepted') and row.get('check', {}).get('missing_connection_records') == 0:
        grade = 'Complete'
    elif row.get('checked_progress') and row.get('accepted'):
        grade = 'Improved'
    else:
        grade = 'Checked' if row.get('accepted') else 'Retained'
    if 'placement' in stage:
        task, upcoming = 'Placement', 'Access planning'
    elif 'reservation' in stage:
        task, upcoming = 'Access', 'Routing'
    elif 'guided' in stage:
        task, upcoming = 'Routing', 'Repair'
    elif 'planning' in stage:
        grade, task, upcoming = 'Unchecked', 'Planning', 'Access'
    else:
        task, upcoming = 'Repair', 'Verify'
    if grade == 'Complete':
        upcoming = 'Nothing'  # checked with zero opens: no repair is left
    print(f'Status: {grade} | Stage: {task} | Next: {upcoming} | Goal: Zero opens', flush=True)


# ---- Part 5: MetricCollector ----


class MetricCollector:
    """Collects the measurements of one trial that rules react to; the evaluator returns them as `metrics`.

    Call the methods as the evaluator reaches each stage, then put `values` into `result.json`. Every
    measurement is `dict(value, support, unit, source)`. `support` is the number of things the value was
    measured over; with a support of 0 the value is None, never an invented 0, and rules ignore it. These
    are observations for choosing settings. They are never acceptance checks.
    """

    def __init__(self, design: Design) -> None:
        self.design = design
        self.values = {}

    def put(self, name: str, value: float | None, support: int, unit: str, source: str) -> None:
        """Store one named measurement."""
        self.values[name] = measurement(value, support, unit, source)

    def placement(self, candidate: Candidate, placed: Mapping[str, Any]) -> None:
        """After placement: how far related parts ended up from each other, and how crowded the board looks.

        `candidate` gives pad positions; `placed` is the placement report. Relationships are the declared
        "keep these near each other" pairs of the design, each with a target distance.
        """
        pads = candidate.pads()
        excess = []
        by_kind = defaultdict(list)
        for rel in self.design.get('relationships', []):
            target = rel.get('target_nm', 0)
            a, b = rel.get('a', {}).get('pads', []), rel.get('b', {}).get('pads', [])
            if not a or not b:
                continue
            distance = min(math.hypot(pads[i].x - pads[j].x, pads[i].y - pads[j].y) for i in a for j in b)
            by_kind[rel.get('kind', 'unknown')].append(distance / 1e6)
            if target <= 0:
                continue
            excess.append((max(0, distance / target - 1), rel.get('weight', 1)))
        # Passive-layout metrics: nearest related pad-centre distance per
        # relationship kind in mm, p50/p90 over the board. A trend, not a gate.
        for kind, values in sorted(by_kind.items()):
            values.sort()
            for label, q in (('p50', 0.5), ('p90', 0.9)):
                index = min(len(values) - 1, int(q * (len(values) - 1) + 0.5))
                self.put(
                    f'{kind}_distance_{label}_mm',
                    values[index],
                    len(values),
                    'mm',
                    'nearest related pad centres at placement',
                )
        weight = sum(w for _, w in excess)
        self.put(
            'relationship_excess',
            sum(x * w for x, w in excess) / weight if weight else None,
            len(excess) if weight else 0,
            'normalized excess',
            'placed declared relationship pad centers',
        )
        anneal = placed.get('joint', {}).get('anneal', {})
        demand = anneal.get('route_demand', {})
        overflow = demand.get('coarse_overflow_final')
        self.put(
            'coarse_overflow_per_pad',
            overflow / max(1, len(pads)) if overflow is not None else None,
            len(pads) if overflow is not None else 0,
            'overflow / pad',
            'placement coarse demand proxy',
        )
        ratio = anneal.get('inflation', {}).get('max_tile_ratio')
        self.put('max_tile_ratio', ratio, int(ratio is not None), 'ratio', 'placement tile occupancy proxy')

    def access(self, report: Mapping[str, Any]) -> None:
        """After pad escape planning: how many unescaped signal pads are blocked, and by what.

        Counts only terminals that got no escape and are not served by a plane: blocked by pads of their own
        package, blocked by a neighbouring part, or left out although a legal alternative existed.
        """
        terminals = report.get('diagnosis', report).get('terminals', [])
        uncovered = [
            t
            for t in terminals
            if t.get('selected', -1) < 0 and t.get('kind') == 'uncovered' and t.get('plane', -1) < 0
        ]
        for name, field in [
            ('own_package_blocked', 'own_package_pad_rejections'),
            ('neighbor_blocked', 'neighbor_pad_rejections'),
        ]:
            observed = [t for t in uncovered if field in t]
            self.put(
                name,
                sum(t[field] > 0 for t in observed),
                len(observed),
                'terminals',
                'unselected signal escape pad rejections',
            )
        legal = [t for t in uncovered if 'alternative_count' in t or 'alternatives' in t]
        self.put(
            'selection_conflicts',
            sum(t.get('alternative_count', len(t.get('alternatives', []))) > 0 for t in legal),
            len(legal),
            'terminals',
            'unselected signal terminals with legal alternatives',
        )

    def global_plan(self, plan: Mapping[str, Any]) -> None:
        """After global planning: the share of planned connections that compete for the same space."""
        tasks = plan.get('tasks')
        conflicts = plan.get('conflicting_task_pairs')
        self.put(
            'global_conflict_ratio',
            conflicts / max(1, tasks) if conflicts is not None and tasks is not None else None,
            tasks or 0,
            'conflicts / task',
            'global allocation proposal; not checked geometry',
        )

    def final(self, candidate: Candidate, row: Mapping[str, Any]) -> dict:
        """After the final check: split nets and opens, then detours and via use of finished nets; returns `values`."""
        check = row.get('check', {})
        groups = check.get('connectivity', {}).get('groups', [])
        counts = Counter(g['net'] for g in groups)
        split = sorted(self.design['nets'][net]['name'] for net, n in counts.items() if n > 1)
        self.put('split_nets', len(split), len(counts), 'nets', 'independent checked partitions')
        self.values['residual_nets'] = dict(
            value=split, support=len(counts), unit='net names', source='independent checked partitions'
        )
        opens = check.get('missing_connection_records')
        self.put('opens', opens, int(opens is not None), 'records', 'independent KiCad check')
        self.route_shape(candidate, counts)
        return self.values

    def route_shape(self, candidate: Candidate, counts: Mapping[int, int]) -> None:
        """Route length relative to a straight-line tree over the pads, and vias per connection.

        Only nets that are completely connected and not served by a plane are measured; a partly routed net
        would look deceptively short. The tree length is a reference to compare trials by, not a lower bound.
        """
        copper = list(candidate.copper())
        pads = candidate.pads()
        planes = {p.get('net') for p in self.design.get('planes', [])}
        nets = self.design.get('nets', [])
        lengths, vias = defaultdict(float), Counter()
        for c in copper:
            lengths[c.net] += math.hypot(c.x1 - c.x2, c.y1 - c.y2)
            vias[c.net] += c.drill_nm > 0
        ratios, completed_vias, connections = [], 0, 0
        for index, net in enumerate(nets):
            name = net.get('name', str(index))
            if index in planes or name in planes or counts.get(index) != 1:
                continue
            points = [(p.x, p.y) for i, p in enumerate(pads) if self.design['pads'][i]['net'] == index]
            if len(points) < 2 or lengths[index] <= 0:
                continue
            mst = spanning_tree_length(points)
            if mst:
                ratios.append(lengths[index] / mst)
                completed_vias += vias[index]
                connections += len(points) - 1
        self.put(
            'completed_route_stretch',
            sum(ratios) / len(ratios) if ratios else None,
            len(ratios),
            'length / Euclidean pad MST reference',
            'completed non-plane nets',
        )
        self.put(
            'vias_per_connection',
            completed_vias / connections if connections else None,
            connections,
            'vias / connection',
            'completed non-plane nets',
        )


def measurement(value: float | None, support: int, unit: str, source: str) -> dict:
    """One measurement record; the value is dropped when nothing supports it."""
    return dict(value=value if support else None, support=support, unit=unit, source=source)


def spanning_tree_length(points: Sequence[tuple[float, float]]) -> float:
    """Length of the shortest tree of straight lines that joins all points (a minimum spanning tree)."""
    nearest = [math.inf] * len(points)
    nearest[0] = 0
    remaining = set(range(len(points)))
    total = 0
    while remaining:
        i = min(remaining, key=lambda j: nearest[j])
        total += nearest[i]
        remaining.remove(i)
        for j in remaining:
            nearest[j] = min(nearest[j], math.dist(points[i], points[j]))
    return total


# ---- Part 6: case reports and replay capture ----


# Short words for requirement ids in a summary line (None: not shown, the opens already say it).
REQUIREMENT_WORDS = {'routing-complete': None, 'explicit-copper': 'copper', 'reference': 'plane-ref',
                     'at-port': 'port', 'rel': 'relation'}  # fmt: skip


def use_color(stream: Any) -> bool:
    """True when stream is a terminal that takes colour: a tty, TERM not dumb, NO_COLOR not set."""
    isatty = getattr(stream, 'isatty', None)
    return bool(isatty and isatty()) and os.environ.get('TERM', '') != 'dumb' and 'NO_COLOR' not in os.environ


def summary_lines(cases: Iterable[Mapping[str, Any]], color: bool = False) -> list:
    """One line per case: opens (and DRC errors), then the hard requirements that do not pass and the soft
    ones and DRC warnings, one word per requirement kind, then the case time. With color, problems are red
    (hard) and yellow (soft); without, the lines are plain text."""

    def paint(text, code):
        return f'\033[{code}m{text}\033[0m' if color else text

    lines = []
    for case in sorted(cases, key=lambda c: (c.get('board', ''), c.get('seed', 0))):
        check = (case.get('retained') or {}).get('check') or {}
        head = f'{case.get("board")} s{case.get("seed")}: '
        if not check:
            lines.append(head + paint('failed', 31) + ' ' + str((case.get('error') or {}).get('message', ''))[:70])
            continue
        hard, soft = [], []
        for item in check.get('requirements', []):
            if item.get('status') == 'pass' or item.get('cls') not in ('hard', 'soft'):
                continue
            key = item['id'].split(':')[0]
            word = REQUIREMENT_WORDS.get(key, key)
            target = hard if item['cls'] == 'hard' else soft
            if word and word not in target:
                target.append(word)
        opens, errors, warnings = (
            check.get('missing_connection_records'),
            check.get('physical_errors'),
            check.get('warnings'),
        )
        counts = f'{opens} opens' + (f', {errors} DRC errors' if errors else '')
        text = head + (paint(counts, 31) if opens or errors else counts)
        if hard:
            text += ' | ' + paint(' '.join(hard), 31)
        if soft or warnings:
            text += ' | ' + paint(' '.join(soft + ([f'{warnings} DRC warnings'] if warnings else [])), 33)
        if case.get('campaign_case_s'):
            passes = len(case.get('feedback_rounds') or [1])
            text += f' | {case["campaign_case_s"] / 60:.1f} min' + (f' in {passes} passes' if passes > 1 else '')
        lines.append(text)
    return lines


def case_timing(case: Mapping[str, Any]) -> dict:
    """Seconds of one pass by stage: the stages that vary from seed to seed, and the rest (routing, repair,
    polish and the checks) as one figure."""
    trials = sum(item.get('seconds', 0) for item in case.get('scoped_placement_trials') or [])
    fanout = case.get('fanout_trial') or {}
    parts = dict(
        placement=max(0, case.get('placement_s', 0) - trials),
        placement_trials=trials,
        links=case.get('local_connections_s', 0),
        critical=case.get('critical_s', 0),
        fanout_trial=fanout.get('seconds', 0),
    )
    parts['route_and_checks'] = max(0, case.get('case_wall_s', 0) - sum(parts.values()))
    timing = {k: round(v, 1) for k, v in parts.items()}
    timing.update(
        total=round(case.get('case_wall_s', 0), 1),
        fanout_plans=(fanout.get('fallback') or {}).get('plans', 0),
        fanout_untested=(fanout.get('fallback') or {}).get('untested_sides', 0),
    )
    return timing


def timing_text(timing: Mapping[str, float]) -> str:
    """case_timing as one line of minutes."""

    def minutes(v):
        return f'{v / 60:.1f}'

    text = f'{minutes(timing["total"])} min = place {minutes(timing["placement"])}'
    if timing['placement_trials']:
        text += f' + placement trials {minutes(timing["placement_trials"])}'
    text += f' + links {minutes(timing["links"])} + critical {minutes(timing["critical"])}'
    text += f' + fanout trial {minutes(timing["fanout_trial"])}'
    if timing['fanout_plans']:
        untested = f', {timing["fanout_untested"]} sides untested' if timing['fanout_untested'] else ''
        text += f' ({timing["fanout_plans"]} fallback plans{untested})'
    return text + f' + route and checks {minutes(timing["route_and_checks"])}'


REPLAY_TOOL = "import sys\n\nfrom pcbdc.flow import main\n\nraise SystemExit(main(['run', *sys.argv[1:]]))\n"


def package_campaign(output: Path, *, argv: Sequence[str]) -> dict | None:
    """Replay capture: pack the run's source snapshot, native library, the stock 3D models its bundles use and
    its command into output/replay.pdcr (pcbdc.replay), with the observed stage digests per case."""
    from pcbdc.project import digest
    from pcbdc.replay import outcomes, pack

    if os.environ.get('PCBDC_REPLAY_CAPTURE') == '0':  # set by pcbdc.replay.run for the runs it replays
        return None
    started = time.perf_counter()
    output = Path(output).resolve()
    report = json.loads((output / 'report.json').read_text())
    snapshot = output / 'reproduction/source'
    if not (snapshot / 'project/pcbdc.toml').exists():
        raise ValueError('Replay needs the captured project sources')
    context, step = 'context0', 'step0'
    files = {}
    for path in snapshot.rglob('*'):
        if not path.is_file() or '__pycache__' in path.parts:
            continue
        relative = path.relative_to(snapshot).as_posix()
        if relative.startswith('build/'):
            continue
        prefix = f'contexts/{context}/' if relative.startswith('project/') else f'contexts/{context}/engine/'
        files[prefix + relative] = path
    library = next(p for p in (snapshot / 'build').iterdir() if p.suffix in ('.dylib', '.so') and 'native' in p.name)
    files[f'contexts/{context}/engine/build/libpcbdc_native{library.suffix}'] = library
    files[f'contexts/{context}/engine/build/build-info.json'] = snapshot / 'build/build-info.json'
    # The stock models compilation resolved travel with the package, not the host KiCad's library.
    for case in report.get('cases', []):
        if not case.get('bundle'):
            continue
        bundle = Path(case['bundle']) if Path(case['bundle']).is_absolute() else output / case['bundle']
        design = json.loads((bundle / 'design.json').read_text())
        assets = {a['identity']: a for a in design['assets']}
        for component in design['components']:
            for model in json.loads(component['metadata_json']).get('models', []):
                uri, asset = model.get('uri'), model.get('asset')
                if not uri or not asset:
                    continue
                match = re.fullmatch(r'\$\{(?:KICAD10_3DMODEL_DIR|KISYS3DMOD)\}/(.+)', uri)
                if match:
                    files[f'contexts/{context}/models/{match[1]}'] = bundle / assets[asset]['path']
                elif Path(uri).is_absolute():
                    raise ValueError('Cannot package an absolute model URI: ' + uri)
    contexts = {
        context: dict(
            source_digest=report.get('source_digest', digest(report.get('sources', {}))),
            library_sha256=file_digest(library),
            source_unchanged=report.get('source_unchanged'),
            machine=report.get('machine'),
        )
    }
    # The replay format runs a project tool: a two-line tool in the package starts the run command.
    files[f'contexts/{context}/project/tools/pcbdc_flow.py'] = REPLAY_TOOL.encode()
    arguments = list(argv)[1:]  # argv without its leading 'run'
    arguments[arguments.index('--output') + 1] = {'output': step}
    observed = [
        dict(board=case.get('board'), seed=case.get('seed'), feedback_rounds=case.get('feedback_rounds', []),
             stages=[dict(stage=r['stage'], sequence=r['sequence'], accepted=r.get('accepted'),
                          physical_digest=r.get('physical_digest'), reason=r.get('selection_reasons'))
                     for r in case.get('iterations', [])])
        for case in report.get('cases', [])
    ]  # fmt: skip
    steps = [dict(id=step, context=context, target='project-tools/pcbdc_flow.py', args=arguments,
                  detail_args=['--access-diagnostics', 'full'], expected=outcomes(report), observed_path=observed)]  # fmt: skip
    result = pack(output / 'replay.pdcr', files=files, contexts=contexts, roots={}, steps=steps,
                  provenance=dict(scope='Self-contained source/command lineage',
                                  timed_replay='Geometry may diverge; regenerate independent acceptance on every replay'))  # fmt: skip
    result['pack_s'] = time.perf_counter() - started
    return result
