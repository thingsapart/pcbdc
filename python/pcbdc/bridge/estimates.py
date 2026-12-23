# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Duration estimates for bridge jobs, learned from earlier jobs of the same kind.

Each finished job becomes a small sample: its kind (`family`, e.g. the script and its phase), the board's
workload measured from compiled design JSON (components, pads, connections, area, layers, fine-pad share),
the machine and the native-source fingerprint. A new job is predicted from the matching samples, weighted by
age (14-day half-life), scaled by workload, and shown by `status` and `watch` as a typical time and range.
Estimates are for display only; they never change limits or scheduling.

The cache `<queue>/estimates.json` holds at most 256 compact samples (never logs or geometry), drops samples
older than 90 days whenever it is refreshed, and may be deleted at any time.

    estimate(job, status, jobs_directory, cache) -> dict(seconds, lower_s, upper_s, samples, ...) or None

Parts:
1. workload features of a job
2. the sample cache
3. prediction
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import statistics
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pcbdc.board import Report

HALF_LIFE = 14 * 86400
MAX_AGE = 90 * 86400
MAX_SAMPLES = 256
_LAST_REFRESH = {}


# ---- Part 1: workload features of a job ------------------------------------------------------------------------


def read(path: Path | str, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def option(args: Sequence[str], name: str, default: str | None = None) -> str | None:
    for i, arg in enumerate(args):
        if arg == name and i + 1 < len(args):
            return args[i + 1]
        if str(arg).startswith(name + '='):
            return str(arg).split('=', 1)[1]
    return default


def complexity(design: Mapping[str, Any]) -> Report | None:
    components, pads, nets = design.get('components', []), design.get('pads', []), design.get('nets', [])
    if not pads:
        return None
    points = design.get('outline', {}).get('vertices', [])
    area = (
        abs(sum(a['x'] * b['y'] - a['y'] * b['x'] for a, b in zip(points, points[1:] + points[:1]))) / 2e12
        if points
        else 0
    )
    for cutout in design.get('cutouts', []):
        p = cutout.get('vertices', [])
        if p:
            area -= abs(sum(a['x'] * b['y'] - a['y'] * b['x'] for a, b in zip(p, p[1:] + p[:1]))) / 2e12
    by_net = {}
    for pad in pads:
        net = pad.get('net', -1)
        if net >= 0:
            by_net[net] = by_net.get(net, 0) + 1
    links = sum(max(0, n - 1) for n in by_net.values())
    layer_mask = 0
    for net in nets:
        layer_mask |= net.get('allowed_layers', 0)
    layers = max(1, layer_mask.bit_count())
    fine = sum(0 < min(p.get('size', {}).get('x', 0), p.get('size', {}).get('y', 0)) < 500000 for p in pads) / len(pads)
    density = len(pads) / max(area, 1)
    work = (len(components) + 0.25 * len(pads) + links) * (1 + min(3, 8 * density)) * (1 + fine) * 3 / layers
    return dict(
        components=len(components),
        pads=len(pads),
        nets=len(nets),
        connections=links,
        area_mm2=round(max(0, area), 3),
        routing_layers=layers,
        fine_pad_fraction=round(fine, 3),
        work=work,
    )


def features(job: Mapping[str, Any], status: Mapping[str, Any] | None = None) -> Report | None:
    """Read compiled JSON only; never import a product's board source."""
    status = status or {}
    args = job.get('args', [])
    project = Path(job.get('project') or '.')
    target = Path(job.get('target', '')).name
    if job.get('coordinator'):
        return None
    request_path = option(args, '--evaluate') or option(args, '--prepare')
    request = read(project / request_path, {}) if request_path else {}
    action = request.get('action', {})
    request_root = (project / request_path).parent.parent.parent if option(args, '--evaluate') else None
    if request_root and not action:
        history = read(request_root / 'report.json', {}).get('ledger', [])
        trial = Path(request_path).parent.name
        row = next((r for r in history if str(r.get('index', '')).zfill(4) == trial), {})
        action = dict(kind=row.get('kind'), parameters=row.get('parameters', {}))
    phase = action.get('kind') or ('prepare' if option(args, '--prepare') else 'job')
    if target in ('unittest', 'pcbdc'):
        phase = next((str(a) for a in args if not str(a).startswith('-')), 'tests' if target == 'unittest' else 'job')
    family = target + ':' + phase
    board = request.get('board') or action.get('parameters', {}).get('board') or option(args, '--board')
    candidates = []
    if request_root:
        candidates.append(request_root / 'inputs/base/design.json')
    if request.get('output'):
        candidates.append(Path(request['output']) / 'inputs/base/design.json')
    output = option(args, '--output')
    if output:
        output = project / output
        candidates.append(output / 'inputs/base/design.json')
        if board:
            candidates += [output / 'bundles' / board / 'design.json', output / board / 'design.json']
    # A compact feature vector saved in status survives deletion of run artifacts.
    known = status.get('estimate_features')
    design = next((d for p in candidates if (d := read(p)) and 'pads' in d), None)
    measures = complexity(design) if design else (known or {}).get('complexity')
    if not board and design:
        board = design.get('name')
    settings = action.get('parameters', {}).get('settings', {})
    effort = max(
        0.25,
        min(
            4.0,
            (max(1, settings.get('global_iterations', 32)) / 32) ** 0.25
            * (max(1, settings.get('repair_trials', 64)) / 64) ** 0.1,
        ),
    )
    work = measures['work'] * effort if measures else None
    return dict(
        family=family,
        project=str(project.resolve()),
        board=board,
        complexity=measures,
        work=work,
        native=status.get('native_fingerprint'),
        machine=status.get('machine'),
        host=status.get('host'),
    )


# ---- Part 2: the sample cache ----------------------------------------------------------------------------------


def finished_epoch(status: Mapping[str, Any]) -> float | None:
    if status.get('finished_epoch'):
        return status['finished_epoch']
    try:
        return time.mktime(time.strptime(status['finished'], '%Y-%m-%d %H:%M:%S'))
    except (KeyError, TypeError, ValueError):
        return None


def prune(samples: Iterable[Report], now: float) -> list[Report]:
    by_id = {
        s['id']: s
        for s in samples
        if 0 <= now - s['ended'] <= MAX_AGE and s.get('seconds', 0) > 0 and math.isfinite(s['seconds'])
    }
    return sorted(by_id.values(), key=lambda s: s['ended'], reverse=True)[:MAX_SAMPLES]


def weight(sample: Mapping[str, Any], now: float) -> float:
    return 2 ** (-max(0, now - sample['ended']) / HALF_LIFE)


def refresh(jobs: Path | str, cache: Path | str, now: float | None = None) -> Report:
    now = time.time() if now is None else now
    jobs, cache = Path(jobs), Path(cache)
    state = read(cache, {})
    if now - _LAST_REFRESH.get(str(cache), -math.inf) < 30 and state:
        return state
    samples = prune(state.get('samples', []), now)
    seen = {s['id']: s for s in samples}
    for p in sorted(jobs.glob('*/status.json'), reverse=True)[: MAX_SAMPLES * 2]:
        status = read(p, {})
        ended = finished_epoch(status)
        if (
            status.get('state') != 'finished'
            or status.get('returncode') != 0
            or not ended
            or not 0 <= now - ended <= MAX_AGE
        ):
            continue
        if p.parent.name in seen:
            if status.get('host'):
                seen[p.parent.name]['host'] = status['host']
            continue
        job = read(p.parent / 'job.json', {})
        data = features(job, status)
        seconds = status.get('execution_s', status.get('elapsed_s'))
        if not data or not seconds or not math.isfinite(seconds):
            continue
        samples.append(dict(id=p.parent.name, ended=ended, seconds=seconds, **data))
    state = dict(
        version=1,
        half_life_days=14,
        delete_after_days=90,
        max_samples=MAX_SAMPLES,
        updated=now,
        samples=prune(samples, now),
    )
    cache.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache.with_name(cache.name + '.tmp-' + str(os.getpid()))
    temporary.write_text(json.dumps(state, separators=(',', ':')) + '\n')
    os.replace(temporary, cache)
    _LAST_REFRESH[str(cache)] = now
    return state


# ---- Part 3: prediction ----------------------------------------------------------------------------------------


def predict(
    feature: Mapping[str, Any] | None, samples: Sequence[Mapping[str, Any]], *, now: float | None = None
) -> Report | None:
    if not feature:
        return None
    now = time.time() if now is None else now
    candidates = []
    for sample in prune(samples, now):
        if sample['family'] != feature['family']:
            continue
        if sample.get('host') and feature.get('host') and sample['host'] != feature['host']:
            continue
        if sample.get('machine') and feature.get('machine') and sample['machine'] != feature['machine']:
            continue
        w = weight(sample, now)
        if sample.get('native') and feature.get('native') and sample['native'] != feature['native']:
            w *= 0.25
        if sample.get('project') != feature.get('project'):
            if not sample.get('work') or not feature.get('work'):
                continue
            w *= 0.5
        if not feature.get('work') or not sample.get('work'):
            if sample.get('board') != feature.get('board'):
                continue
        candidates.append((sample, w))
    if not candidates:
        return None
    training_candidates = candidates
    same_board = [
        (sample, w)
        for sample, w in candidates
        if feature.get('board')
        and sample.get('board') == feature['board']
        and sample.get('project') == feature.get('project')
    ]
    if len(same_board) >= 2:
        candidates = same_board
    # Learn a workload exponent only with several distinct board sizes. Until
    # then use a conservative scaling prior and learn the recent runtime level.
    measured = [(math.log(s['work']), math.log(s['seconds']), w) for s, w in training_candidates if s.get('work')]
    exponent = 0.6
    if len(measured) >= 5 and len({round(x, 2) for x, _, _ in measured}) >= 3:
        total = sum(w for _, _, w in measured)
        mx = sum(x * w for x, _, w in measured) / total
        my = sum(y * w for _, y, w in measured) / total
        variance = sum(w * (x - mx) ** 2 for x, _, w in measured)
        covariance = sum(w * (x - mx) * (y - my) for x, y, w in measured)
        exponent = max(0.2, min(1.5, (covariance + 2 * 0.6) / (variance + 2)))
    scaled = []
    for sample, w in candidates:
        ratio = feature['work'] / sample['work'] if feature.get('work') and sample.get('work') else 1
        ratio = max(0.125, min(8, ratio))
        scaled.append((math.log(sample['seconds']) + exponent * math.log(ratio), w))
    total = sum(w for _, w in scaled)
    mean = sum(v * w for v, w in scaled) / total
    deviation = math.sqrt(sum(w * (v - mean) ** 2 for v, w in scaled) / total)
    spread = max(math.log(1.25), deviation) if len(scaled) >= 4 and total >= 3 else max(math.log(1.7), deviation)
    return dict(
        seconds=math.exp(mean),
        lower_s=math.exp(mean - spread),
        upper_s=math.exp(mean + spread),
        samples=len(candidates),
        effective_samples=round(total, 2),
        workload_exponent=round(exponent, 3),
        basis='board workload + recent timings' if feature.get('work') else 'recent matching jobs',
    )


def estimate(
    job: Mapping[str, Any], status: Mapping[str, Any], jobs: Path | str, cache: Path | str, now: float | None = None
) -> Report | None:
    now = time.time() if now is None else now
    model = refresh(jobs, cache, now)
    args = job.get('args', [])
    output = option(args, '--output')
    report = read(Path(job.get('project') or '.') / output / 'report.json', {}) if output else {}
    if job.get('coordinator') and report.get('kind') == 'bounded-checked-board-search':
        cap = report.get('limits', {}).get('evaluations')
        time_cap = report.get('limits', {}).get('seconds')
        if cap is None:
            return None  # an until-cancel search has no predicted completion
        measured = [
            r.get('evaluation_s', r.get('wall_s')) for r in report.get('ledger', []) if r.get('returncode') == 0
        ]
        measured = [v for v in measured if v and v > 0]
        if not measured:
            return None
        typical = statistics.median(measured[-12:])
        remaining = max(0, cap - report.get('evaluations', 0)) * typical
        active = report.get('active')
        if active:
            request = Path(active['directory']) / 'request.json'
            if request.exists():
                remaining -= min(typical, max(0, now - request.stat().st_mtime))
        elapsed = max(0, now - status.get('run_started_epoch', status.get('started_epoch', now)))
        if time_cap is not None:
            remaining = min(remaining, max(0, time_cap - elapsed))
        upper = elapsed + 1.5 * remaining
        if time_cap is not None:
            upper = min(time_cap, upper)
        return dict(
            seconds=elapsed + remaining,
            lower_s=elapsed + 0.7 * remaining,
            upper_s=max(elapsed, upper),
            samples=len(measured),
            effective_samples=len(measured),
            basis='recent trials; explicit budget cap',
        )
    return predict(features(job, status), model['samples'], now=now)
