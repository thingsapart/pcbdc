# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Export the exact board to KiCad and let KiCad judge it.

The native engine places and routes a candidate but does not certify its own result. `export_kicad` writes
the candidate (the same poses, the same copper) as a KiCad project and `check_kicad` runs KiCad's design
rule check on that file, reads back the connectivity KiCad sees after filling the zones, and gives every
declared requirement a verdict. The rest of this file compares that verdict with what the native engine
claimed and turns it into acceptance decisions.

    from pcbdc.check import export_kicad, check_kicad, physical_acceptance, compare_connectivity

    export_kicad(candidate, 'out/board.kicad_pcb')
    check = check_kicad('out/board.kicad_pcb')
    check['status']                    # 'checked-routing-complete' or 'checked-incomplete'
    check['missing_connection_records'], check['physical_errors']
    check['blocking_requirements']     # hard requirements that did not pass
    physical_acceptance(candidate, check)['ok']
    native = candidate.report()['routing']['connectivity']
    compare_connectivity(native, check['connectivity'], fill_dependent_nets(design, check['connectivity']))

KiCad is needed for the first two calls: `kicad-cli`, found by `kicad_cli()` (PATH, then the standard install
locations; set PCBDC_KICAD_CLI to override), and KiCad's own Python, found by `kicad_python()` (set
PCBDC_KICAD_PYTHON to override). Export and inspection run in `kicad_worker.py` under that interpreter;
one worker process stays alive per job. PCBDC_KICAD_PRIORITY (utility, background or normal) sets how much of
the machine KiCad may take.

Parts
  1. Export: export_kicad and its steps
  2. Check: check_kicad, the verdict per requirement, measured
  3. Native against checked connectivity: partition_index, compare_connectivity, preserve_connectivity,
     fill_dependent_nets, audit_planes, physical_acceptance
  4. Repair requests from a check: plane_feedback
  5. Reusing a check of the same state: seal, reuse
  6. Running KiCad: kicad_cli, kicad_python, kicad_command, KicadWorker, checker_slot
  7. Campaign acceptance: ranking_report, assess_global, campaign_gates
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import re
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc.artifacts import candidate_binding, dumps, reference_entry
from pcbdc.project import digest, file_digest
from pcbdc.audits import kicad_id
from pcbdc.compiler import atomic_write, publish_asset

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.compiler import Design
    from pcbdc.engine import Candidate

# The script that runs under KiCad's Python. It is started by path, not imported.
WORKER_SCRIPT = Path(__file__).with_name('kicad_worker.py')

# ---- Part 1: export ----


def export_kicad(
    candidate: Candidate,
    output: Path | str,
    *,
    python: str | None = None,
    global_guides: Mapping[str, Any] | None = None,
    shared_assets: bool = True,
) -> Report:
    """Write the candidate as the KiCad board `output` with its project, library table and assets.

    The board is built by the KiCad worker, saved, loaded again, and its pads are compared with the native
    ones; a mismatch raises after the report (`<stem>.export.json`) is written. The result is not yet checked
    by DRC. python: run a one-off worker with this interpreter instead of the persistent one. global_guides:
    guides to draw on user layers (never copper). shared_assets=False copies assets instead of linking them."""
    start = time.perf_counter()
    source = candidate.database.path
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Trial exports share immutable files. A new portable handoff can explicitly
    # request regular copies without rewriting any earlier project.
    for asset in candidate.database.manifest['assets']:
        destination = output.parent / asset['path']
        publish_asset(source / asset['path'], destination, asset['sha256'], shared=shared_assets)
    request = dict(
        bundle=str(source),
        output=str(output),
        poses=[p.dictionary() for p in candidate.poses()],
        copper=[c.dictionary() for c in candidate.copper()],
        result=str(output.with_suffix('.export.json')),
    )
    request['json_sha256'] = candidate.database.manifest['json_sha256']
    if global_guides is not None:
        if global_guides['report']['pose_digest'] != candidate.report()['pose_digest']:
            raise ValueError('Global guides do not describe this placement')
        request['global_guides'] = global_guides
    request_path = output.with_suffix('.request.json')
    design = candidate.database.design
    project = kicad_project(design, output.with_suffix('.kicad_pro').name)
    atomic_write(output.with_suffix('.kicad_pro'), (json.dumps(project, indent=2) + '\n').encode())
    atomic_write(output.parent / 'fp-lib-table', footprint_library_table(design).encode())
    atomic_write(request_path, (json.dumps(request) + '\n').encode())
    interpreter = python or kicad_python()
    if python is None:
        KICAD_WORKER.call(request_path, 60 * KICAD_TIMEOUT_SCALE)
    else:
        subprocess.run(
            kicad_command([interpreter, str(WORKER_SCRIPT), str(request_path)]),
            check=True,
            capture_output=True,
            text=True,
            timeout=60 * KICAD_TIMEOUT_SCALE,
        )
    # pcbnew can normalize/save project settings while saving and reloading a
    # board. Publish the intended versioned settings after that process exits.
    atomic_write(output.with_suffix('.kicad_pro'), (json.dumps(project, indent=2) + '\n').encode())
    atomic_write(
        output.with_suffix('.rules.json'),
        (
            json.dumps(dict(project=project, physical_digest=candidate.report()['physical_digest']), indent=2) + '\n'
        ).encode(),
    )
    report = json.loads(Path(request['result']).read_text())
    report['planes_verified'] = audit_planes(design, report['connectivity'])
    errors = pad_mismatches(candidate, report['pad_positions'])
    report.update(
        export_s=time.perf_counter() - start,
        native_coordinate_errors=errors,
        physical_digest=candidate.report()['physical_digest'],
    )
    atomic_write(output.with_suffix('.export.json'), (json.dumps(report, indent=2) + '\n').encode())
    if errors:
        raise ValueError(f'{len(errors)} native/KiCad coordinate or connectivity mismatches; see export report')
    return report


def kicad_project(design: Design, filename: str) -> Report:
    """Contents of the KiCad project file: the board's fabrication limits as DRC floors and one net class
    per net with its clearance and track width."""
    rules = design['rules']
    fields = {
        'clearance_nm': 'min_clearance',
        'track_width_nm': 'min_track_width',
        'via_diameter_nm': 'min_via_diameter',
        'via_drill_nm': 'min_through_hole_diameter',
        'hole_clearance_nm': 'min_hole_to_hole',
        'pad_hole_clearance_nm': 'min_hole_clearance',
        'annular_nm': 'min_via_annular_width',
        'edge_nm': 'min_copper_edge_clearance',
    }
    floors = {target: rules[source] / 1e6 for source, target in fields.items()}
    floors['min_through_hole_diameter'] = rules['min_hole_nm'] / 1e6
    floors['min_hole_to_hole'] = max(rules['hole_clearance_nm'], rules['pad_hole_clearance_nm']) / 1e6
    floors['min_hole_clearance'] = rules['clearance_nm'] / 1e6
    classes = [
        dict(
            name='Default',
            priority=2147483647,
            tuning_profile='',
            clearance=rules['clearance_nm'] / 1e6,
            track_width=rules['track_width_nm'] / 1e6,
            via_diameter=rules['via_diameter_nm'] / 1e6,
            via_drill=rules['via_drill_nm'] / 1e6,
        )
    ]
    assignments = {}
    for i, net in enumerate(design['nets']):
        name = 'Net-' + str(i)
        classes.append(
            dict(
                name=name,
                priority=i,
                tuning_profile='',
                clearance=net['clearance_nm'] / 1e6,
                track_width=net['width_nm'] / 1e6,
                via_diameter=rules['via_diameter_nm'] / 1e6,
                via_drill=rules['via_drill_nm'] / 1e6,
            )
        )
        assignments[net['name']] = [name]
    return dict(
        meta=dict(filename=filename, version=3),
        board=dict(design_settings=dict(meta=dict(version=2), rules=floors, drc_exclusions=[])),
        net_settings=dict(
            meta=dict(version=5), classes=classes, netclass_assignments=assignments, netclass_patterns=[]
        ),
    )


def footprint_library_table(design: Design) -> str:
    """Text of the project's `fp-lib-table`: every footprint library of the design, inside the project."""
    libraries = {
        c['footprint'].split(':', 1)[0]: str(Path(design['assets'][c['asset']]['path']).parent)
        for c in design['components']
    }
    return (
        '(fp_lib_table\n'
        + ''.join(
            '(lib (name '
            + json.dumps(name)
            + ') (type "KiCad") (uri '
            + json.dumps('${KIPRJMOD}/' + path)
            + ') (options "") (descr "Frozen compiler asset"))\n'
            for name, path in sorted(libraries.items())
        )
        + ')\n'
    )


def pad_mismatches(candidate: Candidate, pad_positions: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[Report]:
    """Pads of the saved board that differ from the native candidate in number, net, position (more than
    2 nm), layers, size or drill. pad_positions: {reference: [pad]} as reported by the worker."""
    native = list(candidate.pads())
    design = candidate.database.design
    errors = []
    for c in design['components']:
        actual = {p['uuid']: p for p in pad_positions[c['reference']]}
        expected = design['pads'][c['first_pad'] : c['first_pad'] + c['pad_count']]
        for offset, p in enumerate(expected):
            a = actual[kicad_id(design['name'], p['identity'])]
            n = native[c['first_pad'] + offset]
            expected_net = design['nets'][p['net']]['name'] if p.get('net', -1) >= 0 else ''
            layers = [i for i in range(len(design['layers'])) if p['copper_layers'] & (1 << i)]
            if (
                a['number'] != p['number']
                or a['net'] != expected_net
                or abs(a['x'] - n.x) > 2
                or abs(a['y'] - n.y) > 2
                or a['layers'] != layers
                or a['size'] != [p['size']['x'], p['size']['y']]
                or a['drill'] != [p['drill']['x'], p['drill']['y']]
            ):
                errors.append(
                    dict(
                        ref=c['reference'],
                        pad=p['number'],
                        native=[n.x, n.y],
                        kicad=[a['x'], a['y']],
                        net=[expected_net, a['net']],
                    )
                )
    return errors


# ---- Part 2: check ----


def check_kicad(board: Path | str, *, timeout: float = 60) -> Report:
    """Run KiCad's DRC on an exported board and inspect what KiCad sees; returns the check and writes it to
    `<stem>.check.json`.

    The check holds the counts of opens, errors and warnings, the connectivity after zone fill, the findings
    of the independent copper audit and a verdict per declared requirement. It raises when KiCad fails or
    when the checked file no longer holds the exported copper, rules or net classes. Waits for a checker
    slot first when PCBDC_CHECKER_DIRECTORY limits the number of concurrent checks."""
    with checker_slot() as wait_s:
        result = _check_kicad(board, timeout=timeout)
    result['checker_wait_s'] = wait_s
    return result


def _check_kicad(board, *, timeout=60):
    board = Path(board).resolve()
    report_path = board.with_suffix('.drc.json')
    start = time.perf_counter()
    raw, drc_process_s = _run_drc(board, report_path, timeout)
    request = json.loads(board.with_suffix('.request.json').read_text())
    connectivity, inspection_s = _inspect_checked_board(board, request, timeout)
    planes_verified = audit_planes(json.loads((Path(request['bundle']) / 'design.json').read_text()), connectivity)
    binding = json.loads(board.with_suffix('.rules.json').read_text())
    _require_exported_state(board, request, connectivity, binding['project'])
    violations = raw.get('violations', [])
    design = json.loads((Path(request['bundle']) / 'design.json').read_text())
    declared = declared_overlap_errors(design, violations)
    errors = [v for v in violations if v.get('severity') == 'error' and v not in declared]
    warnings = [v for v in violations if v.get('severity') == 'warning']
    opens = raw.get('unconnected_items', [])
    board_sha256 = hashlib.sha256(board.read_bytes()).hexdigest()
    if connectivity['board_sha256'] != board_sha256:
        raise RuntimeError('Connectivity inspection does not match the checked board')
    result = dict(
        board_sha256=board_sha256,
        missing_connection_records=len(opens),
        physical_errors=len(errors),
        declared_overlaps=len(declared),
        warnings=len(warnings),
        drc_s=time.perf_counter() - start,
        kicad_priority=KICAD_PRIORITY,
        drc_process_s=drc_process_s,
        inspection_s=inspection_s,
        status='checked-routing-complete' if not errors and not opens else 'checked-incomplete',
        design_verified=False,
        rules_verified=True,
        planes_verified=planes_verified,
        raw_report=str(report_path),
        connectivity=connectivity,
        error_types=sorted({v.get('type', 'unknown') for v in errors}),
    )
    result.update(physical_digest=binding['physical_digest'], independent_rule_findings=connectivity['rule_findings'])
    if connectivity['rule_findings'] or any(row['status'] != 'pass' for row in connectivity.get('explicit_copper', [])):
        result['status'] = 'checked-incomplete'
    design = json.loads((Path(request['bundle']) / 'design.json').read_text())
    requirements = requirement_verdicts(design, connectivity, result['status'])
    result['requirements'] = requirements
    result['route_quality'] = connectivity.get('route_quality')
    result['blocking_requirements'] = [r for r in requirements if r['cls'] == 'hard' and r['status'] != 'pass']
    # Lean runs reference <stem>.connectivity.json instead of embedding it (artifacts.load_check reads both forms).
    atomic_write(board.with_suffix('.check.json'), dumps(result).encode())
    return result


def _run_drc(board, report_path, timeout):
    """KiCad's DRC with zones refilled and the board saved: (parsed report, seconds the process took)."""
    start = time.perf_counter()
    process = subprocess.run(
        kicad_command(
            [
                kicad_cli(),
                'pcb',
                'drc',
                '--format',
                'json',
                '--all-track-errors',
                '--refill-zones',
                '--save-board',
                '--output',
                str(report_path),
                str(board),
            ]
        ),
        capture_output=True,
        text=True,
        timeout=timeout * KICAD_TIMEOUT_SCALE,
    )
    drc_process_s = time.perf_counter() - start
    if process.returncode != 0 or not report_path.is_file():
        raise RuntimeError(f'KiCad DRC failed ({process.returncode}): {process.stderr or process.stdout}')
    return json.loads(report_path.read_text()), drc_process_s


def _inspect_checked_board(board, request, timeout):
    """Ask the worker what the saved, refilled board contains: (connectivity inspection, seconds)."""
    inspect_path = board.with_suffix('.inspect.request.json')
    inspect_result = board.with_suffix('.connectivity.json')
    atomic_write(
        inspect_path,
        (
            json.dumps(
                dict(
                    mode='inspect',
                    bundle=request['bundle'],
                    output=str(board),
                    result=str(inspect_result),
                    json_sha256=request.get('json_sha256'),
                )
            )
            + '\n'
        ).encode(),
    )
    inspection_started = time.perf_counter()
    KICAD_WORKER.call(inspect_path, timeout * KICAD_TIMEOUT_SCALE)
    inspection_s = time.perf_counter() - inspection_started
    return json.loads(inspect_result.read_text()), inspection_s


def _require_exported_state(board, request, connectivity, expected):
    """Raise unless the checked board still has the exported copper and the project still has the exported
    fabrication rules, net classes and net class assignments. expected: the project written at export."""

    def copper_key(c):
        a, b = sorted(((c['x1'], c['y1']), (c['x2'], c['y2'])))
        return (*a, *b, c['width_nm'], c['drill_nm'], c['net'], c['layers'])

    if sorted(map(copper_key, connectivity['copper'])) != sorted(map(copper_key, request['copper'])):
        raise RuntimeError('Checked copper differs from the exact exported candidate')
    actual = json.loads(board.with_suffix('.kicad_pro').read_text())
    actual_rules = actual['board']['design_settings']['rules']
    for key, value in expected['board']['design_settings']['rules'].items():
        if key not in actual_rules or abs(actual_rules[key] - value) > 1e-9:
            raise RuntimeError('KiCad project fabrication rule changed: ' + key)
    actual_classes = {row['name']: row for row in actual['net_settings']['classes']}
    for row in expected['net_settings']['classes']:
        if row['name'] not in actual_classes or any(
            abs(actual_classes[row['name']].get(key, -1) - row[key]) > 1e-9
            for key in ('clearance', 'track_width', 'via_diameter', 'via_drill')
        ):
            raise RuntimeError('KiCad netclass rules changed: ' + row['name'])
    if actual['net_settings'].get('netclass_assignments') != expected['net_settings']['netclass_assignments']:
        raise RuntimeError('KiCad netclass assignments changed')


# Requirement kind -> the list in the worker's inspection that holds its measured rows.
COPPER_CHECKS = {
    'power-width': 'power_widths',
    'power-width-current': 'power_width_currents',
    'diff-pair': 'diff_pairs',
    'net-class': 'critical_nets',
    'signal-path': 'signal_paths',
    'plane-path': 'plane_paths',
    'sense-tap': 'sense_taps',
    'net-keepout': 'net_keepouts',
    'plane-reference': 'reference_continuity',
    'impedance': 'impedances',
}


def requirement_verdicts(design: Design, connectivity: Mapping[str, Any], status: str) -> list[Report]:
    """One row per declared requirement with its status and reason, from the evidence in the inspection.
    A requirement nothing here can check stays 'unverified' (or 'unsupported' when it is hard).
    status: the status of the check so far, which decides 'routing-complete'."""
    requirements = []
    for item in json.loads(design['intent_json']).get('requirements', []):
        row = dict(item, status='unverified', reason='No independent checker for this declared requirement')
        if item['id'] == 'routing-complete':
            row.update(
                status='pass' if status == 'checked-routing-complete' else 'fail',
                reason='Exact copper, original rules, zone fill, DRC and independent copper audit',
            )
        elif item['id'] == 'single-sided-smt':
            failures = [
                c['reference']
                for c in design['components']
                if not json.loads(c['metadata_json'])['exclude_from_position_files']
                and connectivity['assembly_sides'][c['reference']]['smd']
                and connectivity['assembly_sides'][c['reference']]['bottom']
            ]
            row.update(
                status='fail' if failures else 'pass', reason='Checked machine-placement sides', components=failures
            )
        elif item.get('check') == 'explicit-copper-net':
            evidence = next(
                (
                    r
                    for r in connectivity.get('explicit_copper', [])
                    if 'explicit-copper:' + r['net_name'] == item['id']
                ),
                None,
            )
            if evidence:
                row.update(status=evidence['status'], reason=evidence['scope'] + measured(evidence), evidence=evidence)
        elif item.get('check') == 'pin-proximity':
            evidence = next((r for r in connectivity.get('pin_proximity', []) if r['id'] == item['id']), None)
            if evidence:
                row.update(status=evidence['status'], reason=evidence['scope'] + measured(evidence), evidence=evidence)
        elif item.get('check') == 'routed-path':  # the run's measure_support_paths stage replaces this row
            row.update(reason='routed copper of a datasheet need: measured after this check by pcbdc run '
                       '(pcbdc.sim.extract.support_paths), not by the KiCad check alone')  # fmt: skip
        elif item.get('check') == 'relative-placement':
            evidence = next((r for r in connectivity.get('relative_placement', []) if r['id'] == item['id']), None)
            if evidence:
                row.update(status=evidence['status'], reason=evidence['scope'] + measured(evidence), evidence=evidence)
        elif item.get('check') == 'power-audit':
            evidence = next(
                (r for r in connectivity.get('power', {}).get('requirements', []) if r['id'] == item['id']), None
            )
            if evidence:
                row.update(status=evidence['status'], reason=evidence['reason'])
            else:
                row.update(status='unsupported', reason='No checked power-model evidence for this requirement')
        elif item.get('check') == 'netlist':
            evidence = next(
                (r for r in json.loads(design['intent_json']).get('annotation_findings', []) if r['id'] == item['id']),
                None,
            )
            if evidence:
                row.update(status=evidence['status'], reason=evidence['reason'], evidence=evidence['evidence'])
        elif item.get('check') in COPPER_CHECKS:
            evidence = next(
                (r for r in connectivity.get(COPPER_CHECKS[item['check']], []) if r['id'] == item['id']), None
            )
            if evidence:
                row.update(status=evidence['status'], reason=evidence['scope'] + measured(evidence), evidence=evidence)
        elif item['cls'] == 'hard':
            row.update(status='unsupported')
        requirements.append(row)
    return requirements + quality_rows(connectivity.get('route_quality')) + paste_rows(connectivity.get('paste_vias'))


# What the soft route-quality rows accept (audits.route_quality): a net may run up to this much longer than the
# spanning tree of its pads, may have at most this much narrow track away from its pads, and may pass between no
# pads of another part. They are soft: reported in summaries and the check, never blocking.
DETOUR_LIMIT, NECK_LIMIT_MM = 1.5, 2.0
SIGNAL_SLACK_MM = 5.0  # a short signal may be this much longer than its spanning tree whatever the ratio


def quality_rows(quality: Mapping[str, Any] | None) -> list[Report]:
    """Soft rows `detour:<net>` and `necks:<net>` for every net route_quality measured, however it was routed.
    A measurement that failed in the worker gives one unverified row naming the error; a check made before the
    measurement existed has none."""
    if quality is None:
        return []
    if 'error' in quality:
        return [dict(id='quality:measure', cls='soft', text='Route quality of the saved copper is measured',
                     check='route-quality', status='unverified', reason=quality['error'])]  # fmt: skip
    rows = []
    for net, q in quality['nets'].items():
        measured_rows = (
            ('detour', f'Routed length is at most {DETOUR_LIMIT} times the pad spanning tree', q['detour'] is not None,
             q['detour'] is not None and q['detour'] <= DETOUR_LIMIT,
             f'; length {q["length_mm"]:.1f} mm, spanning tree {q["reference_mm"]:.1f} mm, detour {q["detour"]}'
             if q['detour'] is not None else '; net not routed or has fewer than two pads'),
            ('necks', f'Narrow track further than 1.5 mm from a pad of the net at most {NECK_LIMIT_MM:g} mm, and '
             'no passage between two pads of another part', q['length_mm'] > 0,
             q['narrow_far_mm'] <= NECK_LIMIT_MM and q['between_pads'] == 0,
             f'; {q["narrow_far_mm"]:.1f} mm narrow in the open, {q["between_pads"]} passages between pads'),
        )  # fmt: skip
        for kind, text, known, ok, said in measured_rows:
            rows.append(
                dict(
                    id=f'{kind}:{net}',
                    cls='soft',
                    text=text,
                    check='route-quality',
                    status='pass' if known and ok else 'fail' if known else 'unverified',
                    reason='Saved track copper against the net pads (audits.route_quality)' + said,
                )
            )
    signals = quality.get('signals') or {}  # absent in a check made before signals were measured
    if signals:
        long = sorted(((r['detour'], n) for n, r in signals.items() if r['detour'] > DETOUR_LIMIT and
                       r['length_mm'] - r['reference_mm'] > SIGNAL_SLACK_MM), reverse=True)  # fmt: skip
        said = ', '.join(f'{n} {signals[n]["length_mm"]:.1f} mm ({d:.1f}x)' for d, n in long[:5])
        said += f' and {len(long) - 5} more' if len(long) > 5 else ''
        rows.append(
            dict(
                id='detour:signals',
                cls='soft',
                text=f'No signal is more than {DETOUR_LIMIT} times its pad spanning tree and {SIGNAL_SLACK_MM:g} mm longer',
                check='route-quality',
                status='fail' if long else 'pass',
                reason='Saved track copper against the net pads (audits.route_quality); '
                + (said or f'{len(signals)} signals measured'),
            )
        )
    return rows


def paste_rows(vias: Sequence[Mapping[str, Any]] | None) -> list[Report]:
    """The soft row `paste-vias` of a board that has vias under solder paste: it fails while one of them has no stated
    treatment. A board without such vias has no row, nor has a check made before they were measured."""
    if not vias:
        return []
    parts = defaultdict(lambda: [0, 0])
    for via in vias:
        parts[via['ref']][0] += 1
        parts[via['ref']][1] += via['treatment'] is None
    untreated = {ref: count for ref, (_, count) in sorted(parts.items()) if count}
    said = ', '.join(f'{count} in the paste of {ref}' for ref, (count, _) in sorted(parts.items()))
    if untreated:
        said += (f'; {sum(untreated.values())} drain solder from the joint: move them between the paste apertures, or order '
                 "them filled and capped and say so with allow_via_in_pad(..., treatment='filled-capped')")  # fmt: skip
    else:
        said += ', ordered resin filled and capped'
    return [dict(id='paste-vias', cls='soft', text='No open via lies under solder paste', check='paste-vias',
                 status='fail' if untreated else 'pass', reason=f'Vias against paste apertures of the saved board: {said}')]  # fmt: skip


def _held(e: Mapping[str, Any], mm: Any) -> str:
    """For a relative_placement: its distance against the limit, and the window the placer held it in."""
    from pcbdc.intent import placer_window

    if e.get('max_distance_nm') is None:
        return ''
    dx, dy = placer_window(e)
    return (
        f', {mm(e["distance_nm"])} mm apart (limit {mm(e["max_distance_nm"])} mm, a radius; the placer holds dx '
        f'{mm(dx[0])}..{mm(dx[1])} and dy {mm(dy[0])}..{mm(dy[1])} mm, inside it)'
    )


def measured(e: Mapping[str, Any]) -> str:
    """'; measured ...' for a checked annotation: the numbers behind pass/fail, so a report line
    reads 'fail ...; C_X.1 is 5.97 mm from U_Y.1 (limit 3 mm)' instead of only a status."""
    mm = lambda v: f'{v / 1e6:.2f}'
    try:
        if 'legs' in e:  # a signal path (audits.audit_signal_paths)
            legs = ', '.join(f'{leg["net"]} {mm(leg["length_nm"])} mm and {leg["vias"]} vias' for leg in e['legs'])
            skew = f', skew {mm(e["skew_nm"])} mm' if 'skew_nm' in e else ''
            return f'; {e["net"]}: {mm(e["length_nm"])} mm and {e["vias"]} vias end to end ({legs}){skew}'
        if 'used_layers' in e and 'length_nm' in e:  # a net class (audits.audit_net_classes)
            near = ''.join(f', {mm(g)} mm from {n}' for n, g in e['nearest_nm'].items() if g is not None)
            return (f'; {e["net"]}: {mm(e["length_nm"])} mm of track, {e["area_mm2"]:.2f} mm2, {e["vias"]} vias, '
                    f'on {",".join(e["used_layers"]) or "no layer"}{near}')  # fmt: skip
        if 'impedance_said' in e:
            return '; ' + e['impedance_said']
        if 'distance_nm' in e and 'maximum_nm' in e:
            return (
                f'; {e["b"]} is {mm(e["distance_nm"])} mm from {e["a"]} (limit {mm(e["maximum_nm"])} mm)'
                if e['distance_nm'] is not None
                else f'; {e["a"]} or {e["b"]} not found on the board'
            )
        if 'offset_nm' in e:
            return f'; {e["b"]} is ({mm(e["offset_nm"][0])}, {mm(e["offset_nm"][1])}) mm from {e["a"]}' + _held(e, mm)
        if 'current_fraction' in e and 'fraction' not in e:
            frac = e['current_fraction']
            w = e.get('worst_short') or {}
            return (
                f'; {e["net"]}: {mm(e["current_ok_nm"])} of {mm(e["on_path_nm"])} mm on-path length meets its '
                "current's width"
                + (f' ({frac:.0%}, required {e["min_fraction"]:.0%})' if frac is not None else '')
                + f', {mm(e["off_path_nm"])} mm off-path'
                + (
                    f'; worst {mm(w["width_nm"])} mm where {mm(w["required_width_nm"])} mm is needed at '
                    f'({w["x_mm"]}, {w["y_mm"]})'
                    if w
                    else ''
                )
            )
        if 'fraction' in e:
            return (
                f'; {e["net"]}: {mm(e["wide_nm"])} of {mm(e["total_nm"])} mm at {mm(e["preferred_width_nm"])} mm or '
                f'wider ({e["fraction"]:.0%}, required {e["min_fraction"]:.0%})'
            )
        if 'skew_nm' in e:
            return (
                f'; {e["a"]}/{e["b"]}: lengths {mm(e["length_a_nm"])}/{mm(e["length_b_nm"])} mm, skew '
                f'{mm(e["skew_nm"])} (limit {mm(e["max_skew_nm"])}), '
                f'uncoupled {mm(e["uncoupled_a_nm"])}/{mm(e["uncoupled_b_nm"])} mm (limit {mm(e["max_uncoupled_nm"])})'
            )
        if 'uncovered_nm' in e:
            u = e['uncovered_nm']
            worst = max(u.items(), key=lambda kv: kv[1]) if isinstance(u, dict) and u else None
            gap = (e.get('longest_gap_nm') or {}).get(worst[0]) if worst else None
            within = f' within {mm(e["max_distance_nm"])} mm' if e.get('max_distance_nm') else ''
            return (
                (
                    f'; {worst[0]}: {mm(worst[1])} mm without a reference plane{within} (limit '
                    f'{mm(e["max_uncovered_nm"])} mm'
                    + (f', longest stretch {mm(gap)} mm' if gap is not None else '')
                    + ')'
                )
                if worst
                else ''
            )
        if 'groups' in e and 'net_name' in e:
            return (
                f'; {e["net_name"]} is in {e["groups"] if isinstance(e["groups"], int) else len(e["groups"])} '
                'separate copper group(s)'
            )
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    return ''


# ---- Part 3: native against checked connectivity ----
#
# Connectivity is a list of groups, each dict(net=index, pads=[pad indices]): the pads of one net that are
# joined by copper. The native engine reports its own groups; the check reports the groups KiCad finds.


def partition_index(
    connectivity: Mapping[str, Any], expected: Mapping[int, int] | None = None
) -> dict[int, tuple[int, int]]:
    """Reject missing, repeated, mixed-net or malformed terminal partitions."""
    result = {}
    for i, g in enumerate(connectivity['groups']):
        net, pads = g['net'], g['pads']
        if not isinstance(net, int) or net < 0 or not pads:
            raise ValueError('Malformed terminal partition')
        for pad in pads:
            if (
                not isinstance(pad, int)
                or pad < 0
                or pad in result
                or (expected is not None and expected.get(pad) != net)
            ):
                raise ValueError('Repeated or incorrect terminal/net identity')
            result[pad] = (net, i)
    if expected is not None and set(result) != set(expected):
        raise ValueError('Terminal partition coverage is incomplete')
    return result


def compare_connectivity(
    native: Mapping[str, Any],
    checked: Mapping[str, Any],
    plane_nets: Collection[int] = (),
    expected: Mapping[int, int] | None = None,
) -> Report:
    """Compare terminal partitions, allowing only checked plane-fill additions."""
    if not native.get('verified'):
        return dict(agree=False, reason='native contact graph not verified')
    try:
        native_index = partition_index(native, expected)
        actual = partition_index(checked, {p: net for p, (net, _) in native_index.items()})
    except (KeyError, TypeError, ValueError) as error:
        return dict(agree=False, reason=str(error))
    false_connections = []
    for g in native['groups']:
        destinations = {actual.get(p) for p in g['pads']}
        if None in destinations or len(destinations) != 1:
            false_connections.append(g)
    plane_nets = set(plane_nets)
    expected_groups = {(g['net'], tuple(sorted(g['pads']))) for g in native['groups'] if g['net'] not in plane_nets}
    observed = {(g['net'], tuple(sorted(g['pads']))) for g in checked['groups'] if g['net'] not in plane_nets}
    return dict(
        agree=not false_connections and expected_groups == observed,
        false_native_connections=false_connections,
        exact_signal_partitions=expected_groups == observed,
        native_groups=len(native['groups']),
        checked_groups=len(checked['groups']),
        plane_nets_with_fill_dependent_connectivity=sorted(plane_nets),
    )


def preserve_connectivity(previous: Mapping[str, Any], current: Mapping[str, Any]) -> Report:
    """Whether every group of pads that was connected in the previous check is still connected."""
    try:
        old = partition_index(previous)
        actual = partition_index(current, {p: net for p, (net, _) in old.items()})
    except (KeyError, TypeError, ValueError) as error:
        return dict(preserved=False, reason=str(error), split_groups=[])
    splits = [g for g in previous['groups'] if len({actual[p] for p in g['pads']}) != 1]
    return dict(
        preserved=not splits,
        split_groups=splits,
        scope='all previously checked terminal partitions, including filled planes',
    )


def fill_dependent_nets(design: Design, checked: Mapping[str, Any]) -> list[int]:
    """Net indices whose checked partitions may legitimately join through filled copper: declared
    planes plus the best-effort heat-spreader zones ('heat:<ref>') present in the checked board.
    A heat zone merging its net's pads on an incomplete board is not a native disagreement. Native
    false connections are still rejected for every net."""
    nets = [p['net'] for p in design['planes']]
    heat = {q['net'] for q in checked.get('planes', []) if str(q.get('name', '')).startswith('heat:')}
    nets += [i for i, n in enumerate(design['nets']) if n['name'] in heat and i not in nets]
    return nets


def audit_planes(design: Design, inspection: Mapping[str, Any]) -> bool:
    """True when the saved board has exactly the declared planes with their net, layer, rules and outline;
    raises when one is missing or changed. False for a design without declared planes."""
    expected = design.get('planes')
    if expected is None:
        return False
    # Best-effort heat-spreader zones (Board.heat_spreader, named 'heat:<ref>') are not declared planes.
    actual = {p['name']: p for p in inspection['planes'] if not str(p['name']).startswith('heat:')}
    if len(actual) != len(expected):
        raise RuntimeError('KiCad plane count/identity mismatch')

    def loop(points):
        values = [(p['x'], p['y']) for p in points]
        index = min(range(len(values)), key=values.__getitem__)
        forward = values[index:] + values[:index]
        backward = [forward[0], *reversed(forward[1:])]
        return tuple(min(forward, backward))

    for p in expected:
        q = actual.get(p['name'])
        wanted = dict(
            net=design['nets'][p['net']]['name'],
            layer=p['layer'],
            **{
                k: p[k]
                for k in (
                    'clearance_nm',
                    'min_thickness_nm',
                    'thermal',
                    'thermal_gap_nm',
                    'thermal_spoke_width_nm',
                    'priority',
                    'remove_islands',
                )
            },
        )
        if (
            q is None
            or any(q[k] != v for k, v in wanted.items())
            or loop(q['outline']) != loop(p['outline']['vertices'])
            or sorted(loop(h) for h in q['holes']) != sorted(loop(h['vertices']) for h in p['holes'])
        ):
            raise RuntimeError('KiCad plane geometry/rules changed: ' + p['name'])
    return True


# KiCad errors a declared overlap of two parts (Board.physical['overlaps']) covers: their courtyards overlapping, and a
# non-plated hole of one inside the other's courtyard (a locating peg beside a part's body, under its courtyard).
DECLARED_OVERLAP_TYPES = ('courtyards_overlap', 'npth_inside_courtyard')


def declared_overlap_errors(design: Mapping[str, Any], violations: Sequence[Mapping[str, Any]]) -> list:
    """The KiCad error violations that are a declared overlap between exactly the two declared parts."""
    names = [c['reference'] for c in design['components']]
    ids = {kicad_id(design['name'], ref): i for i, ref in enumerate(names)}
    index = {ref: i for i, ref in enumerate(names)}
    allowed = {tuple(sorted((p['a'], p['b']))) for p in design.get('allowed_overlaps', [])}
    out = []
    for v in violations:
        if v.get('severity') != 'error' or v.get('type') not in DECLARED_OVERLAP_TYPES:
            continue
        parts = set()
        for item in v.get('items', []):
            if item.get('uuid') in ids:
                parts.add(ids[item['uuid']])
            else:  # a pad ('NPTH pad of REF') or a footprint ('Footprint REF') named in the description
                m = re.search(r'(?: of |^Footprint )(\S+)', item.get('description', ''))
                if m and m.group(1) in index:
                    parts.add(index[m.group(1)])
        if len(parts) == 2 and tuple(sorted(parts)) in allowed:
            out.append(v)
    return out


def physical_acceptance(candidate: Candidate, check: Mapping[str, Any]) -> Report:
    """Whether the check's DRC errors are all overlaps the design declared as allowed (DECLARED_OVERLAP_TYPES),
    with no finding of the independent copper audit: dict(ok, declared_exceptions, new_errors)."""
    design = candidate.database.design
    errors = [v for v in json.loads(Path(check['raw_report']).read_text())['violations'] if v['severity'] == 'error']
    exceptions = len(declared_overlap_errors(design, errors))
    independent = len(check['independent_rule_findings'])
    return dict(
        ok=exceptions == len(errors) and not independent,
        declared_exceptions=exceptions,
        new_errors=len(errors) - exceptions + independent,
    )


# ---- Part 4: repair requests from a check ----


def plane_feedback(candidate: Candidate, check: Mapping[str, Any], board: Path | str) -> Report:
    """Where the fill of a plane net leaves pads in separate groups, the pad pairs to bridge so that each
    net becomes one group again (shortest first, nearest pads). Only for this exact checked candidate."""
    board = Path(board)
    physical = candidate.report()['physical_digest']
    if (
        check.get('physical_digest') != physical
        or hashlib.sha256(board.read_bytes()).hexdigest() != check['board_sha256']
    ):
        raise ValueError('Zone feedback does not describe this exact checked candidate')
    if not check['planes_verified'] or not check['rules_verified']:
        raise ValueError('Zone feedback requires independently audited planes and rules')
    design = candidate.database.design
    pads = candidate.pads()
    rows = []
    pairs = []
    for net in sorted({p['net'] for p in design['planes']}):
        groups = [g['pads'] for g in check['connectivity']['groups'] if g['net'] == net]
        groups.sort(key=lambda g: (-len(g), g))
        remaining = list(groups[1:])
        joined = list(groups[0]) if groups else []
        bridges = []
        # Prim-style requests connect checked terminal partitions. A proposed
        # bridge is never imported as a fill-connectivity certificate.
        while remaining:
            distance, a, b, index = min(
                (abs(pads[a].x - pads[b].x) + abs(pads[a].y - pads[b].y), a, b, i)
                for i, g in enumerate(remaining)
                for a in joined
                for b in g
            )
            bridges.append(dict(a=a, b=b, manhattan_nm=distance))
            pairs.append((a, b))
            joined.extend(remaining.pop(index))
        rows.append(
            dict(
                net=net,
                terminal_partitions=groups,
                required_bridges=bridges,
                filled_regions=[
                    dict(name=p['name'], count=p['filled_regions'])
                    for p in check['connectivity']['planes']
                    if p['net'] == design['nets'][net]['name']
                ],
            )
        )
    return dict(
        version=1,
        physical_digest=physical,
        board_sha256=check['board_sha256'],
        plane_nets=rows,
        pairs=pairs,
        fill_verified=True,
        scope='checked terminal connectivity; thermal and physical findings remain independent',
        physical_errors=check['physical_errors'],
        rule_findings=check['independent_rule_findings'],
    )


# ---- Part 5: reusing a check of the same state ----
#
# A stage that leaves the board unchanged may publish the previous check instead of running KiCad again. The
# evidence written by `seal` binds the accepted check to its exact files and to the live checker of this
# process. `reuse` copies it only while all of that still holds; anything missing or changed, and any
# evidence from another process, falls back to an independent check.

_SESSION = uuid.uuid4().hex

_SUFFIXES = ('.kicad_pcb', '.kicad_pro', '.rules.json', '.request.json', '.drc.json', '.connectivity.json')


def seal(candidate: Candidate, row: Report) -> None:
    """Bind the accepted check, exact artifacts and loaded checker context."""
    if not row.get('accepted'):
        return
    stem = Path(row['checkpoint']).with_suffix('')
    evidence = dict(
        version=1,
        environment=checker_environment(candidate),
        binding=row['binding'],
        physical_digest=row['physical_digest'],
        check_sha256=digest(row['check']),
        files={suffix: file_digest(stem.with_suffix(suffix)) for suffix in _SUFFIXES},
        checkpoint_sha256=file_digest(row['checkpoint']),
    )
    path = stem.with_suffix('.review-evidence.json')
    atomic_write(path, (json.dumps(evidence, indent=2) + '\n').encode())
    row['review_evidence'] = dict(path=str(path), sha256=file_digest(path))


def reuse(candidate: Candidate, previous: Mapping[str, Any] | None, stem: Path) -> tuple[Report | None, Report]:
    """Return (copied check, provenance), or (None, fallback reason)."""
    try:
        if not previous or not previous.get('accepted'):
            raise ValueError('No accepted parent')
        pointer = previous['review_evidence']
        path = Path(pointer['path'])
        if file_digest(path) != pointer['sha256']:
            raise ValueError('Evidence manifest changed')
        evidence = json.loads(path.read_text())
        physical = candidate.report()['physical_digest']
        if evidence['version'] != 1 or evidence['environment'] != checker_environment(candidate):
            raise ValueError('Checker context changed')
        if evidence['binding'] != candidate_binding(candidate) or previous['binding'] != evidence['binding']:
            raise ValueError('Input binding changed')
        if (
            evidence['physical_digest'] != physical
            or previous['physical_digest'] != physical
            or previous['check']['physical_digest'] != physical
        ):
            raise ValueError('Physical state changed')
        if digest(previous['check']) != evidence['check_sha256']:
            raise ValueError('Check evidence changed')
        if file_digest(previous['checkpoint']) != evidence['checkpoint_sha256']:
            raise ValueError('Checked checkpoint changed')
        source = Path(previous['checkpoint']).with_suffix('')
        for suffix in _SUFFIXES:
            if file_digest(source.with_suffix(suffix)) != evidence['files'][suffix]:
                raise ValueError('Checked artifact changed: ' + suffix)
        if evidence['files']['.kicad_pcb'] != previous['check']['board_sha256']:
            raise ValueError('PCB identity does not match the check')
        db = candidate.database
        if file_digest(db.path / 'design.json') != db.manifest['json_sha256']:
            raise ValueError('Design JSON changed')
        for asset in db.manifest['assets']:
            if file_digest(db.path / asset['path']) != asset['sha256']:
                raise ValueError('Frozen asset changed')
    except (OSError, ValueError, KeyError, TypeError) as error:
        return None, dict(reason=str(error))
    # Publish independent regular copies of the evidence; no parent-run links.
    for suffix in _SUFFIXES:
        shutil.copy2(source.with_suffix(suffix), stem.with_suffix(suffix))
        if file_digest(stem.with_suffix(suffix)) != evidence['files'][suffix]:
            raise ValueError('Checked artifact changed while copying')
    for asset in db.manifest['assets']:
        publish_asset(db.path / asset['path'], stem.parent / asset['path'], asset['sha256'], shared=True)
    # The transport request is relocated; the PCB/project/rules/DRC bytes stay exact.
    request = json.loads(stem.with_suffix('.request.json').read_text())
    request.update(
        bundle=str(db.path), output=str(stem.with_suffix('.kicad_pcb')), result=str(stem.with_suffix('.export.json'))
    )
    atomic_write(stem.with_suffix('.request.json'), (json.dumps(request) + '\n').encode())
    check = copy.deepcopy(previous['check'])
    check['raw_report'] = str(stem.with_suffix('.drc.json'))
    timings = {key: check.get(key) for key in ('drc_s', 'drc_process_s', 'inspection_s', 'checker_wait_s')}
    check.update(drc_s=0, drc_process_s=0, inspection_s=0, checker_wait_s=0, execution='reused-checked-artifact')
    return check, dict(
        board_sha256=check['board_sha256'],
        evidence_sha256=pointer['sha256'],
        original_timings=timings,
        scope='Existing exact checked artifact; no new KiCad execution',
    )


def checker_environment(candidate: Candidate) -> Report:
    """Everything that could change a check's outcome without the board changing: this process and its live
    KiCad worker, the sources of this package, the native library, KiCad's executables and its settings."""
    worker = KICAD_WORKER.process
    if worker is None or worker.poll() is not None:
        raise ValueError('No live checker worker')
    sources = {p.name: file_digest(p) for p in Path(__file__).parent.glob('*.py')}
    return dict(
        session=_SESSION,
        worker=worker.pid,
        review_sources=sources,
        native=candidate.lib.library_sha256,
        python=sys.version,
        kicad_cli=_executable(kicad_cli()),
        kicad_python=_executable(kicad_python()),
        environment={k: v for k, v in os.environ.items() if k.startswith(('KICAD', 'PCBDC_', 'PYTHON'))},
        priority=KICAD_PRIORITY,
        timeout_scale=KICAD_TIMEOUT_SCALE,
    )


def _executable(path):
    path = Path(path).resolve()
    stat = path.stat()
    return dict(
        path=str(path),
        sha256=_executable_digest(
            str(path), (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        ),
    )


@lru_cache(maxsize=32)
def _executable_digest(path, stat_key):
    return file_digest(path)


# ---- Part 6: running KiCad ----


# Where KiCad installs kicad-cli when it is not on PATH (the macOS application bundle keeps it inside).
KICAD_CLI_LOCATIONS = (
    '/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli',
    '/usr/bin/kicad-cli',
    '/usr/local/bin/kicad-cli',
)


def find_kicad_cli() -> str | None:
    """Path of `kicad-cli`, or None: PCBDC_KICAD_CLI, then PATH, then KICAD_CLI_LOCATIONS."""
    configured = os.environ.get('PCBDC_KICAD_CLI')
    if configured:
        return configured
    return shutil.which('kicad-cli') or next((p for p in KICAD_CLI_LOCATIONS if Path(p).is_file()), None)


def kicad_cli() -> str:
    """Path of `kicad-cli`; raises RuntimeError naming the override when KiCad is not found."""
    found = find_kicad_cli()
    if found is None:
        raise RuntimeError(
            'KiCad not found: kicad-cli is not on PATH nor in '
            + ', '.join(KICAD_CLI_LOCATIONS)
            + '. Install KiCad or set PCBDC_KICAD_CLI to its kicad-cli'
        )
    return found


def kicad_python() -> str:
    """Path of KiCad's Python interpreter (the one that can import pcbnew)."""
    configured = os.environ.get('PCBDC_KICAD_PYTHON') or os.environ.get('KICAD_PYTHON')
    if configured:
        return configured
    if sys.platform == 'darwin':
        return '/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3'
    return '/usr/bin/python3'


# KiCad's thread pools take every core. Default 'utility': macOS utility QoS
# (performance cores allowed, lower priority) plus nice, so checks keep most of
# their speed without starving the workstation. 'background' (efficiency cores,
# ~2.5x slower) and 'normal' remain selectable via PCBDC_KICAD_PRIORITY.
# Check durations are reported with this mode and are not comparable across modes.
KICAD_PRIORITY = os.environ.get('PCBDC_KICAD_PRIORITY', 'utility')

KICAD_TIMEOUT_SCALE = {'normal': 1, 'utility': 2}.get(KICAD_PRIORITY, 5)


def kicad_command(argv: Sequence[str]) -> list[str]:
    """argv prefixed so that the command runs at the priority chosen by PCBDC_KICAD_PRIORITY."""
    darwin = sys.platform == 'darwin' and shutil.which('taskpolicy')
    if KICAD_PRIORITY == 'background' and darwin:
        return ['taskpolicy', '-b', *argv]
    if KICAD_PRIORITY == 'utility' and darwin:
        return ['taskpolicy', '-c', 'utility', 'nice', '-n', '10', *argv]
    if KICAD_PRIORITY != 'normal' and shutil.which('nice'):
        return ['nice', '-n', '15', *argv]
    return list(argv)


# The worker ends each request with one of these lines, so that pcbnew's own console output cannot be taken
# for a result. kicad_worker.py prints the same two markers.
WORKER_DONE, WORKER_ERROR = 'PCBDC-DONE', 'PCBDC-ERROR '


class KicadWorker:
    """One persistent pcbnew process per job for export and inspection, so the
    interpreter, pcbnew import and parsed footprints are reused."""

    def __init__(self) -> None:
        self.process = None
        self.lock = threading.Lock()
        self.lines = None
        self.stderr = None

    def start(self) -> None:
        interpreter = kicad_python()
        # stderr goes to a temporary file (a pipe nobody reads could fill and stall the worker); its last
        # lines explain a worker that exits.
        self.stderr = tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace')
        self.process = subprocess.Popen(
            kicad_command([interpreter, '-u', str(WORKER_SCRIPT), '--serve']),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            text=True,
            bufsize=1,
        )
        self.lines = queue.Queue()

        def pump(stream, lines):
            for line in stream:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=pump, args=(self.process.stdout, self.lines), daemon=True).start()

    def call(self, request_path: Path | str, timeout: float) -> None:
        """Hand one request file to the worker and wait until it reports done; raises on its error,
        on a timeout (the worker is killed) or when it exits. Starts the worker when none is alive."""
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self.start()
            try:
                self.process.stdin.write(str(request_path) + '\n')
                self.process.stdin.flush()
            except BrokenPipeError:
                pass  # the worker already exited; its end of stdout reports it below
            deadline = time.monotonic() + timeout
            while True:
                try:
                    line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
                except queue.Empty:
                    self.process.kill()
                    self.process = None
                    raise RuntimeError('KiCad worker timed out')
                if line is None:
                    self.process.wait()
                    self.process = None
                    raise RuntimeError(self.exit_message(kicad_python()))
                if line.startswith(WORKER_DONE):
                    return
                if line.startswith(WORKER_ERROR):
                    raise RuntimeError('KiCad worker failed: ' + json.loads(line[len(WORKER_ERROR) :]))

    def exit_message(self, interpreter: str, lines: int = 20) -> str:
        """'KiCad worker exited', followed by the last lines the worker wrote to stderr."""
        message = f'KiCad worker exited (interpreter {interpreter}; set PCBDC_KICAD_PYTHON to change it)'
        if self.stderr is None:
            return message
        self.stderr.seek(0)
        tail = self.stderr.read().strip().splitlines()[-lines:]
        return message + (':\n' + '\n'.join(tail) if tail else ', printing nothing on stderr')


KICAD_WORKER = KicadWorker()


@contextmanager
def checker_slot() -> Iterator[float]:
    """Hold one of the checker slots shared by all processes of a campaign; yields the seconds waited.

    KiCad checks take every core, so a campaign limits how many run at once, independently of how many
    native evaluations run. PCBDC_CHECKER_DIRECTORY names the directory of lock files and PCBDC_CHECKER_SLOTS
    their number (default 1). Without the directory there is no limit."""
    directory = os.environ.get('PCBDC_CHECKER_DIRECTORY')
    if not directory:
        yield 0.0
        return
    import fcntl

    count = int(os.environ.get('PCBDC_CHECKER_SLOTS', '1'))
    if not 1 <= count <= 32:
        raise ValueError('Expected 1..32 checker slots')
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    streams = [(root / f'{i}.lock').open('a') for i in range(count)]
    start = time.perf_counter()
    held = None
    try:
        while held is None:
            for stream in streams:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                held = stream
                break
            if held is None:
                time.sleep(0.025)
        yield time.perf_counter() - start
    finally:
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)
        for stream in streams:
            stream.close()


# ---- Part 7: campaign acceptance ----
#
# A campaign routes a frozen cohort of cases (board, seed, variant). Acceptance is derived from the evidence
# bound to those cases; a partial campaign cannot pass by leaving cases out.


def ranking_report(cases: Sequence[Mapping[str, Any]]) -> Report:
    """How well early signals predicted the checked outcome across the cases, and whether any case that
    the native engine called complete was not confirmed by its check. Reporting only: ranking by these
    signals stays disabled."""
    observations = []
    false_claims = []
    unchecked = []
    claims = 0
    for case in cases:
        rows = case.get('iterations', [])
        for row in rows:
            if row['native'].get('outcome') != 'complete':
                continue
            claims += 1
            identity = dict(board=case['board'], seed=case['seed'], variant=case.get('variant'), stage=row['stage'])
            if not row.get('check'):
                unchecked.append(identity)
            elif (
                row['check']['missing_connection_records']
                or not row.get('physical', {}).get('ok')
                or not row.get('agreement', {}).get('agree')
            ):
                false_claims.append(identity)
        probe = next((r for r in rows if r['stage'] == 'probe'), None)
        finish = next((r for r in rows if r['stage'] == 'finish'), None)
        if (
            not probe
            or not finish
            or not finish.get('check')
            or probe['operation'].get('error')
            or not probe['native'].get('connectivity', {}).get('verified')
        ):
            continue
        sizes = {}
        for g in probe['native']['connectivity']['groups']:
            if g['net'] not in case.get('plane_nets', []):
                sizes.setdefault(g['net'], []).append(len(g['pads']))
        observations.append(
            dict(
                board=case['board'],
                seed=case['seed'],
                variant=case.get('variant'),
                probe_signal_unresolved=sum(sum(s) - max(s) for s in sizes.values()),
                probe_attempted=probe['native']['attempted_pads'],
                probe_required=probe['native']['required_pads'],
                probe_call_s=probe['operation']['call_s'],
                global_conflicts=case['global']['conflicting_centerline_resources'],
                deeper_checked_opens=finish['check']['missing_connection_records'],
                deeper_physical_ok=finish.get('physical', {}).get('ok', False),
                deeper_agreement=finish.get('agreement', {}).get('agree', False),
                deeper_termination=finish['native']['termination'],
            )
        )
    reliability = {}
    for signal in ('probe_signal_unresolved', 'global_conflicts'):
        counts = dict(concordant=0, discordant=0, predictor_ties=0, outcome_ties=0, excluded_pairs=0)
        for a, b in itertools.combinations(observations, 2):
            if a['board'] != b['board']:
                continue
            if not all(c['deeper_physical_ok'] and c['deeper_agreement'] for c in (a, b)):
                counts['excluded_pairs'] += 1
                continue
            dx = a[signal] - b[signal]
            dy = a['deeper_checked_opens'] - b['deeper_checked_opens']
            if not dx:
                counts['predictor_ties'] += 1
            elif not dy:
                counts['outcome_ties'] += 1
            elif dx * dy > 0:
                counts['concordant'] += 1
            else:
                counts['discordant'] += 1
        comparable = counts['concordant'] + counts['discordant']
        reliability[signal] = dict(
            **counts, comparable_pairs=comparable, concordance=counts['concordant'] / comparable if comparable else None
        )
    return dict(
        enabled=False,
        observations=observations,
        pairwise=reliability,
        native_complete_claims=claims,
        false_native_complete_claims=false_claims,
        unchecked_native_complete_claims=unchecked,
        native_complete_reliability='unobserved'
        if not claims
        else 'unchecked'
        if unchecked
        else 'disagreement'
        if false_claims
        else 'observed-agreement',
        cohort_size=len(cases),
        limitation=(
            'Bounded deeper outcomes, not feasibility truth. Missing coverage/ties/exclusions remain visible. Ranking '
            'disabled; no crossover cohort.'
        ),
    )


def assess_global(
    report: Mapping[str, Any], cohort: Mapping[str, Any], cohort_sha256: str, runtime: Mapping[str, Any]
) -> Report:
    """Whether a global-routing measurement report covers the cohort's grids and seeds, is bound to this
    cohort, machine and engine, and met the convergence and latency limits."""
    errors = []
    if not report:
        return dict(
            verified=False,
            errors=['matching global campaign absent'],
            convergence_and_5s_pass=False,
            target_1s_pass=False,
        )
    metadata = report.get('metadata', {})
    if not metadata.get('measurement_sources_unchanged'):
        errors.append('global measurement sources changed')
    reference = reference_entry(cohort)
    expected_options = cohort['policy']['global']
    required_seeds = cohort['policy']['seeds']
    expected = {(grid, seed) for grid in (100000, 200000) for seed in required_seeds}
    identities = [(round(r['grid_mm'] * 1e6), r['seed']) for r in report.get('results', [])]
    if set(identities) != expected or len(identities) != len(expected) or not report.get('complete'):
        errors.append('global cases missing, duplicated, or unfinished')
    binding = dict(reference['binding'], state_sha256=reference['state_sha256'], cohort_sha256=cohort_sha256)
    for key, wanted in (
        ('binding', binding),
        ('machine_profile', runtime['machine_profile']),
        ('library_sha256', runtime['library_sha256']),
        ('engine_fingerprint', runtime['engine_fingerprint']),
        ('source_sha256', runtime['source_sha256']),
    ):
        if metadata.get(key) != wanted:
            errors.append('global provenance mismatch: ' + key)
    for row in report.get('results', []):
        options = dict(expected_options, grid_nm=round(row['grid_mm'] * 1e6), seed=row['seed'])
        hashes = []
        for mode, cache in (('cold', 'cold'), ('warm', 'shared'), ('persisted_restart', 'persisted')):
            measured = row.get(mode, {})
            provenance = measured.get('provenance', {})
            native = measured.get('report', {})
            if provenance != dict(binding=reference['binding'], options=options, **runtime):
                errors.append('mode provenance mismatch: ' + mode)
            if (
                native.get('pose_digest') != binding['pose_digest']
                or native.get('cache') != cache
                or native.get('evaluator_key') != runtime['engine_fingerprint']
            ):
                errors.append('native global identity/cache mismatch: ' + mode)
            if (
                native.get('grid_nm') != options['grid_nm']
                or native.get('seed') != options['seed']
                or not 0 < native.get('iterations_completed', 0) <= options['iterations']
            ):
                errors.append('native global work/grid/seed mismatch: ' + mode)
            if not measured.get('fixed_work_complete'):
                errors.append('global work comparison incomplete: ' + mode)
            hashes.append(measured.get('geometry_sha256'))
        if not hashes[0] or len(set(hashes)) != 1 or not row.get('geometry_equal'):
            errors.append('cache modes disagree on guides or taps')
    verified = not errors

    def latency(limit):
        return verified and all(
            m['report']['termination'] == 'global-converged'
            and not m['report']['unplanned_connections']
            and not m['report']['conflicting_centerline_resources']
            and 0 < m['python_call_s'] < limit
            for r in report['results']
            for m in (r['cold'], r['warm'], r['persisted_restart'])
        )

    return dict(
        verified=verified,
        errors=sorted(set(errors)),
        convergence_and_5s_pass=latency(5),
        target_1s_pass=latency(1),
        reference_binding=binding,
    )


def campaign_gates(
    cases: Sequence[Mapping[str, Any]],
    cohort: Mapping[str, Any],
    ranking: Mapping[str, Any],
    global_assessment: Mapping[str, Any],
) -> tuple[Report, Report]:
    """(baseline, closure): the named yes/no conditions of a campaign. baseline: the campaign is complete
    and its evidence usable. closure: additionally every board is checked closed and every hard requirement
    passes."""
    expected = {tuple(c) for c in cohort['expected_cases']}
    ids = [(c['board'], c['seed'], c['variant']) for c in cases]
    coverage = set(ids) == expected and len(ids) == len(expected)
    required = {
        (b, s, v) for b in cohort['policy']['boards'] for s in cohort['policy']['seeds'] for v in ('base', 'mutation')
    }
    entries = {(e['board'], e['seed'], e['variant']): e for e in cohort['cases']}
    requirements_known = coverage
    for case in cases:
        entry = entries.get((case['board'], case['seed'], case['variant']))
        requirements_known &= bool(
            entry
            and 'requirements' in case
            and {q['id'] for q in case['requirements'] if q['cls'] == 'hard'} == set(entry['hard_requirements'])
        )
    observed_ok = not ranking['false_native_complete_claims'] and not ranking['unchecked_native_complete_claims']
    baseline = dict(
        complete_required_cohort=coverage and expected == required,
        all_probe_and_finish_paths_operational=coverage and all(c.get('detailed_operational', False) for c in cases),
        all_hard_requirements_classified=requirements_known,
        no_false_or_unchecked_native_claims=observed_ok,
        global_campaign_bound_and_comparable=global_assessment['verified'],
    )
    closure = dict(
        baseline,
        checked_board_closure=coverage
        and all(
            c.get('missing_connection_records') == 0
            and not c.get('rule_findings')
            and c.get('retained_physical', {}).get('ok')
            for c in cases
        ),
        hard_requirements_pass=requirements_known
        and all(q['status'] == 'pass' for c in cases for q in c['requirements'] if q['cls'] == 'hard'),
        global_convergence_and_provisional_5s=global_assessment['convergence_and_5s_pass'],
    )
    return baseline, closure
