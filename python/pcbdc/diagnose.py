# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Explain a run: what to read instead of the log. From the records a run leaves (report.json, every seed's
case.json, the KiCad report and the saved scene of the final board, the compiled design), it says per board and
seed the outcome, every open with its pads, where they are and what stands in front of them, the stage that left
it, what stopped each stage and where its time went, what recurs across seeds, and the smallest next actions:
first those the tool may take itself (options that keep the design's intent), then source changes to make by hand.

    pcbdc summary runs/core-dense-20261129        # writes summary.md and summary.json there, prints the headline
    from pcbdc.diagnose import summarise, write
    found = summarise('runs/core-dense-20261129'); write(found)

`pcbdc run` and `pcbdc place` write the same files at the end of every run. Every statement carries the record it
comes from (`source`); a fact the records do not hold is said to be missing, never guessed. The text has hard
length limits (LIMITS) and puts the most important first; summary.json keeps the bounded detail.

Parts
  1. summarise, write, main
  2. Reading the records of a run (older runs included)
  3. One seed: outcome, opens, stuck pads and what stands in front of them
  4. Stage limits: what stopped each stage and where its time went
  5. Early warnings: readiness of the design, cell copper, slots, layout pressure
  6. Across seeds: recurring opens and blockers, the next actions
  7. Text: headline, summary.md, the lines a run prints, the route-quality and critical-net tables
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc.intent import layout_readiness
from pcbdc.pressure import Layout, _behind, grid_text, measure

if TYPE_CHECKING:
    from pcbdc.board import Report

# Hard limits of the text: lines per board, opens and actions listed per board, lines in all.
LIMITS = dict(board_lines=36, opens=6, actions=6, warnings=4, total_lines=90)
GOAL = 'Zero opens'

# ---- Part 1: summarise, write, main ----


def summarise(run: Path | str, *, pressure: bool = True) -> Report:
    """The summary of a run directory: {run, headline, boards: {name: {...}}, sources}. pressure=False skips the
    layout measures (a few seconds per seed on large boards)."""
    run = Path(run).resolve()
    records = read_run(run)
    boards = {}
    for board, cases in records['boards'].items():
        boards[board] = summarise_board(run, board, cases, records, pressure=pressure)
    return dict(
        run=str(run),
        kind=records['kind'],
        headline=run_headline(boards),
        boards=boards,
        sources=SOURCES,
        missing=sorted({m for b in boards.values() for m in b['missing']}),
    )


def write(summary: Mapping[str, Any], directory: Path | str | None = None) -> list[str]:
    """Write summary.md and summary.json into the run directory (or `directory`); returns the lines printed by a
    run: the headline and one line per board."""
    directory = Path(directory or summary['run'])
    for name, board in summary['boards'].items():
        picture = (board.get('pressure') or {}).pop('_picture', None)
        if picture:
            board['pressure']['picture'] = pressure_picture(
                directory / f'summary-{name}.png', board['pressure'], *picture
            )
        if board.get('pressure'):
            board['pressure']['sides'] = board['pressure']['sides'][:10]
    (directory / 'summary.json').write_text(json.dumps(summary, indent=1, default=str) + '\n')
    (directory / 'summary.md').write_text('\n'.join(markdown(summary)) + '\n')
    return compact_lines(summary)


def pressure_picture(path: Path, measures: Mapping[str, Any], layout: Layout, opens: Sequence) -> str | None:
    """The heat map of courtyard fill with the opens (views.render_pressure); None without Pillow."""
    try:
        from pcbdc.views import render_pressure
    except ImportError:
        return None
    return render_pressure(layout, measures, path, opens=opens)['png']


def main(argv: Sequence[str] | None = None) -> int:
    """`pcbdc summary RUN_DIR [--print]`: summarise an existing run (also an older one); prints the headline and a
    line per board, or the whole summary.md with --print."""
    parser = argparse.ArgumentParser(prog='pcbdc summary', description=__doc__.split('\n\n')[0])
    parser.add_argument('runs', nargs='+', type=Path, metavar='RUN_DIR', help='directory of a pcbdc run or place')
    parser.add_argument('--print', action='store_true', help='print summary.md instead of the short lines')
    parser.add_argument('--no-pressure', action='store_true', help='skip the layout measures')
    args = parser.parse_args(argv)
    status = 0
    for run in args.runs:
        if not run.is_dir():
            print(f'{run}: not a directory')
            status = 1
            continue
        found = summarise(run, pressure=not args.no_pressure)
        lines = write(found)
        print('\n'.join(markdown(found) if args.print else lines))
        print(f'-> {run / "summary.md"}')
    return status


def quality_main(argv: Sequence[str] | None = None) -> int:
    """`pcbdc quality RUN_DIR... [--nets] [--json]`: the route-quality table of every seed-N/final/*.kicad_pcb of
    a run, measured from the board file's text and the bundle's design.json, so it needs no KiCad and no engine and
    works on lean and older runs. --nets adds one line per net; --json prints the whole measurement."""
    from pcbdc.audits import read_board_text, route_quality

    parser = argparse.ArgumentParser(prog='pcbdc quality', description=quality_main.__doc__.split('\n\n')[0])
    parser.add_argument('runs', nargs='+', type=Path, metavar='RUN_DIR', help='directory of a pcbdc run')
    parser.add_argument('--nets', action='store_true', help='one line per net with its measures')
    parser.add_argument('--json', action='store_true', help='print the whole measurement as JSON')
    args = parser.parse_args(argv)
    status, out = 0, {}
    for run in args.runs:
        run = run.resolve()
        boards = defaultdict(list)
        for seed_dir in sorted(run.glob('*/seed-*'), key=lambda p: (p.parent.name, _number(p.name))):
            case = _load(seed_dir / 'case.json') or {}
            design = design_of(run, case, seed_dir.parent.name)
            for path in sorted((seed_dir / 'final').glob('*.kicad_pcb')):
                if design is None:
                    print(f'{path}: no bundle design.json for {seed_dir.parent.name}')
                    status = 1
                    continue
                found = read_board_text(path.read_text())
                measured = route_quality(design, found['tracks'], found['pads'], found['vias'])
                boards[seed_dir.parent.name].append(dict(seed=_number(seed_dir.name), file=path.name, quality=measured))
        if not boards:
            print(f'{run}: no seed-N/final/*.kicad_pcb found')
            status = 1
        out[str(run)] = boards
        for name, rows in boards.items():
            if not args.json:
                lines = quality_lines([dict(r, quality=quality_facts(r['quality'])) for r in rows])
                print('\n'.join([f'{run.name} {name}:', *lines]))
                print(
                    'Ranked by score: '
                    + ' '.join(f's{r["seed"]}' for r in sorted(rows, key=lambda r: r['quality']['score']))
                )
                for r in rows if args.nets else []:
                    for net, q in r['quality']['nets'].items():
                        print(f's{r["seed"]} {net}: length {q["length_mm"]:.1f} mm, reference {q["reference_mm"]:.1f} mm, '
                              f'detour {q["detour"]}, wide {q["wide_share"]}, steps {q["width_steps"]}, '
                              f'short {q["short_pieces"]}, far narrow {q["narrow_far_mm"]} mm, '
                              f'between pads {q["between_pads"]}, vias {q["vias"]}, min width {q["min_width_mm"]} mm')  # fmt: skip
    if args.json:
        print(json.dumps(out, indent=1))
    return status


# ---- Part 2: reading the records ----

SOURCES = dict(
    case='<board>/seed-N/case.json: placement, fanout_trial, iterations (rows of each stage), timing',
    drc='final/*.drc.json: KiCad unconnected items (pads and positions), violations',
    scene='final/*.scene.json: poses, pad centres, copper of the checked board',
    design='bundles/*/design.json: parts, pads, nets, cells, windows',
    report='report.json: recipe options, policy, compiled boards',
    place='<board>/place-check.json: placement-only rows',
)


def read_run(run: Path) -> Report:
    """{kind: 'run'|'place', report, boards: {board: [case, ...]}} from a run directory. A case is the case.json
    of a seed (the pass with the fewest opens when feedback rounds left several), with `_dir` (its directory)
    and `_rounds` (every pass's opens). A placement-only run gives its place-check.json rows as cases."""
    report = _load(run / 'report.json') or _load(run / 'progress.json') or {}
    boards = defaultdict(list)
    for seed_dir in sorted(run.glob('*/seed-*'), key=lambda p: (p.parent.name, _number(p.name))):
        passes = []
        for path in [seed_dir / 'case.json', *sorted(seed_dir.glob('round-*/case.json'))]:
            case = _load(path)
            if case:
                case['_dir'] = str(path.parent)
                passes.append(case)
        if not passes:
            continue
        best = min(passes, key=lambda c: (c.get('opens') is None, c.get('opens') or 0, c.get('round', 0)))
        best['_rounds'] = [dict(round=c.get('round', 0), opens=c.get('opens'), status=c.get('status')) for c in passes]
        boards[seed_dir.parent.name].append(best)
    if boards:
        return dict(kind='run', report=report, boards=dict(boards))
    for check in sorted(run.glob('*/place-check.json')):
        rows = _load(check) or []
        for row in rows:
            row['_dir'] = str(check.parent)
            row['_place'] = True
        boards[check.parent.name] = rows
    return dict(kind='place', report=report, boards=dict(boards))


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _number(name: str) -> int:
    digits = re.findall(r'\d+', name)
    return int(digits[-1]) if digits else 0


def local_path(run: Path, recorded: str | None) -> Path | None:
    """A path a record holds, on this machine: as recorded when it exists, else the same path below the run
    directory (records written on another machine hold that machine's absolute paths)."""
    if not recorded:
        return None
    path = Path(recorded)
    if path.exists():
        return path
    marker = run.name + '/'
    if marker in recorded:
        candidate = run / recorded.split(marker, 1)[1]
        if candidate.exists():
            return candidate
    return None


def design_of(run: Path, case: Mapping[str, Any], board: str) -> Report | None:
    """The compiled design a case routed: its bundle's design.json (the pin-swapped one when there is one)."""
    for recorded in (case.get('bundle'), str(run / 'bundles' / board)):
        path = local_path(run, recorded) if recorded else None
        if path is None and recorded:
            path = run / 'bundles' / Path(recorded).name
        if path and (path / 'design.json').exists():
            return _load(path / 'design.json')
    return None


def final_scene(case: Mapping[str, Any]) -> Path | None:
    """The saved scene of the case's final board (any of the final pictures' scenes: they are one state)."""
    directory = Path(case['_dir']) / 'final'
    found = sorted(directory.glob('*unresolved*.scene.json')) or sorted(directory.glob('*.scene.json'))
    return found[0] if found else None


def placement_scene(case: Mapping[str, Any]) -> Path | None:
    found = sorted((Path(case['_dir']) / 'placement').glob('*.scene.json'))
    return found[0] if found else None


def drc_report(run: Path, case: Mapping[str, Any]) -> Report | None:
    """The KiCad report of the retained (final) state."""
    retained = case.get('retained') or {}
    path = local_path(run, (retained.get('check') or {}).get('raw_report'))
    if path is None:
        found = sorted((Path(case['_dir']) / 'final').glob('*.drc.json'))
        path = found[-1] if found else None
    return _load(path) if path else None


def iteration(case: Mapping[str, Any], stage: str) -> Report:
    """The last recorded row of a stage ('fresh-source-finish', 'final-kicad', ...), {} when there is none."""
    rows = [r for r in case.get('iterations', []) if r.get('stage') == stage]
    return rows[-1] if rows else {}


# ---- Part 3: one seed ----

PAD_RE = re.compile(r'Pad (\S+) \[(.*?)\] of (\S+) on (\S+)')
COPPER_RE = re.compile(r'(Track|Via) \[(.*?)\]')


def seed_facts(run: Path, board: str, case: Mapping[str, Any]) -> Report:
    """Outcome, opens (with pads, sides, positions, copper, blockers, routing attempts), stages and warnings of
    one seed."""
    if case.get('_place'):
        return place_facts(run, board, case)
    design = design_of(run, case, board)
    facts = dict(
        seed=case.get('seed'),
        status=case.get('status'),
        opens=case.get('opens'),
        minutes=round((case.get('case_wall_s') or 0) / 60, 1),
        rounds=case.get('_rounds', []),
        error=(case.get('error') or {}).get('message'),
        stage_failed=case.get('stage') if case.get('status') == 'operation-failed' else None,
        open_rows=[],
        missing=[],
    )
    layout = None
    scene_path = final_scene(case)
    if design is not None and scene_path is not None:
        layout = Layout.from_records(design, _load(scene_path))
    elif case.get('opens'):
        facts['missing'].append('final scene or design: opens without positions of copper')
    drc = drc_report(run, case)
    if drc is not None:
        facts['open_rows'] = open_rows(drc, layout, case)
        facts['warnings_drc'] = dict(Counter(v['type'] for v in drc.get('violations', [])))
    facts['stages'] = stage_limits(case)
    facts['early'] = early_warnings(run, case, design, layout)
    facts['unplanned'] = unplanned_connections(case, design)
    facts['distance_fails'] = distance_fails(case, design)
    facts['hard_rows'] = hard_rows(case)
    facts['quality'] = quality_facts(((case.get('retained') or {}).get('check') or {}).get('route_quality'))
    facts['support_copper'] = support_copper(case)
    facts['critical_nets'] = critical_nets(case)
    facts['_layout'] = layout
    ft = case.get('fanout_trial') or {}
    if ft and not any(k for k in _walk_keys(ft) if 'unplanned' in k and k != 'unplanned'):
        facts['missing'].append('fan-out trial: names of its unplanned connections (the finish plan names its own)')
    if case.get('placement') and not _per_part_rejections(case['placement']):
        facts['missing'].append('placement: rejected poses per part (only the total is recorded)')
    return facts


def open_rows(drc: Mapping[str, Any], layout: Layout | None, case: Mapping[str, Any]) -> list[Report]:
    """One row per KiCad unconnected item: net, its two ends (pad REF.N with side and position, or a track or
    via), whether each pad has copper of its own net, what stands in front of a pad without copper, the stage
    that left it, and the router's failure records for those pads."""
    fanned = {s.get('component') for s in (case.get('fanout_trial') or {}).get('sides', [])}
    failures = routing_failures(case)
    rows = []
    for item in drc.get('unconnected_items', []):
        ends, net = [], None
        for end in item.get('items', []):
            text, pos = end.get('description', ''), end.get('pos', {})
            m = PAD_RE.match(text)
            if m:
                number, net, ref, layer = m.groups()
                row = dict(
                    pad=f'{ref}.{number}', at=[round(pos.get('x', 0), 2), round(pos.get('y', 0), 2)], layer=layer
                )
                if layout is not None:
                    index = _pad_index(layout, ref, number, pos)
                    if index is not None:
                        row.update(side=layout.side(index)[0], copper=layout.pad_copper(index), index=index,
                                   wrong=_behind(layout, index, [p for p, n in enumerate(layout.pad_net)
                                                                 if n == layout.pad_net[index]]))  # fmt: skip
                        if not row['copper']:
                            row['front'] = _short_front(layout.corridor(index))
                        row['part_pads'] = layout.design['components'][layout.pad_part[index]]['pad_count']
                        row['package'] = row['part_pads'] >= 8
                ends.append(row)
            else:
                m = COPPER_RE.match(text)
                net = net or (m.group(2) if m else None)
                ends.append(dict(copper_end=m.group(1).lower() if m else text[:40],
                                 at=[round(pos.get('x', 0), 2), round(pos.get('y', 0), 2)]))  # fmt: skip
        stuck = [e for e in ends if e.get('copper') == 0]
        if stuck:
            on_fanout = any(e['pad'].rpartition('.')[0] in fanned for e in stuck)
            left = 'fan-out' if on_fanout else 'routing'
            why = 'a pad with no copper at all: no escape was laid' + (
                ' at fan-out, and routing and repair did not recover it' if on_fanout else ', routing did not reach it'
            )
        elif 'copper' in str([e.keys() for e in ends]):
            left, why = 'routing', 'both ends have copper: routing and repair left the stubs unjoined'
        else:
            left, why = 'routing', 'copper of the final board not recorded'
        attempts = [failures[e['index']] for e in ends if e.get('index') in failures]
        rows.append(dict(net=net, ends=ends, left=left, why=why, attempts=attempts, source='drc + scene'))
    rows.sort(key=lambda r: (r['left'] != 'fan-out', r['net'] or ''))
    return rows


def unplanned_connections(case: Mapping[str, Any], design: Mapping[str, Any] | None) -> list[Report]:
    """Connections the finish's global plan left unplanned, from its plan-summary.json: {net, a, b (REF.N),
    outcome}. The fan-out trial counts unplanned connections without names; when its count matches, these are
    usually the same ones."""
    plan = _load(Path(case['_dir']) / 'finish' / 'plan-summary.json')
    if not plan or design is None:
        return []
    refs = [c['reference'] for c in design['components']]
    name = lambda p: f'{refs[design["pads"][p]["component"]]}.{design["pads"][p]["number"]}'
    return [
        dict(net=design['nets'][c['net']]['name'], a=name(c['a']), b=name(c['b']), outcome=c['outcome'],
             source='finish/plan-summary.json')
        for c in plan.get('connections', []) if c.get('outcome') != 'planned'
    ][:8]  # fmt: skip


def hard_rows(case: Mapping[str, Any]) -> list[Report]:
    """The checked board's hard requirements that do not pass (blocking_requirements): {id, status, reason}. A
    seed with zero opens and one of these is not a finished board."""
    rows = ((case.get('retained') or {}).get('check') or {}).get('blocking_requirements', [])
    return [dict(id=r.get('id'), status=r.get('status'), check=r.get('check'),
                 reason=' '.join(str(r.get('reason', '')).split())[:160]) for r in rows]  # fmt: skip


def support_copper(case: Mapping[str, Any]) -> list[Report]:
    """Per bound datasheet-need pair, its pad distance and the routed copper between them (measure_support_paths):
    {id, text}, the pairs with a limit first, with the status of each limit row."""
    found = case.get('support_paths') or {}
    limits = defaultdict(list)
    for r in found.get('rows', []):
        pair, _, kind = r['id'].rpartition(':')
        limits[pair].append(f'{kind} {r["status"]}')
    checked = {r['id']: r for r in ((case.get('retained') or {}).get('check') or {}).get('requirements', [])}
    out = []
    for m in found.get('measured', []):
        mm = ((checked.get(m['id']) or {}).get('evidence') or {}).get('distance_nm')
        apart = f'{mm / 1e6:.1f} mm apart, ' if mm is not None else ''
        said = f' [{", ".join(limits[m["id"]])}]' if m['id'] in limits else ''
        out.append(dict(id=m['id'], text=f'{m["id"]}: {apart}{m["text"]}{said}', limited=m['id'] in limits,
                        source='case.json support_paths'))  # fmt: skip
    return sorted(out, key=lambda r: not r['limited'])


def critical_nets(case: Mapping[str, Any]) -> list[Report]:
    """The net-class and signal-path rows of the checked board (Annotations.net_class and signal_path): {net, kind,
    status, cls, text}, the measured copper in a few words; a path is listed by its name, of kind 'path'."""
    out = []
    for r in ((case.get('retained') or {}).get('check') or {}).get('requirements', []):
        if r.get('check') not in ('net-class', 'signal-path'):
            continue
        e = r.get('evidence') or {}
        said = f'{e["length_nm"] / 1e6:.1f} mm, {e["vias"]} vias' if 'length_nm' in e else 'not measured'
        out.append(dict(net=e.get('net') or r['id'].partition(':')[2], kind=e.get('kind') or ('path' if r['check'] == 'signal-path' else ''),
                        status=r['status'],
                        cls=r.get('cls'), text=said))  # fmt: skip
    return out


def critical_net_lines(seeds: Sequence[Mapping[str, Any]]) -> list[str]:
    """The critical-net table of a board: one row per classified net, one column per seed (none: no lines)."""
    nets = {}
    for s in seeds:
        for r in s.get('critical_nets') or ():
            nets.setdefault(r['net'], dict(kind=r['kind'], seeds={}))['seeds'][s['seed']] = r
    if not nets:
        return []
    shown = [s['seed'] for s in seeds if s.get('critical_nets')]
    lines = [
        'Critical nets (measured copper: verdict) [check]:',
        '| Net | Kind | ' + ' | '.join(f's{k}' for k in shown) + ' |',
        '|---|---|' + '---|' * len(shown),
    ]
    for net, n in nets.items():
        cells = [f'{n["seeds"][k]["text"]}: {n["seeds"][k]["status"]}' if k in n['seeds'] else '-' for k in shown]
        lines.append(f'| {net} | {n["kind"]} | ' + ' | '.join(cells) + ' |')
    return lines


def distance_fails(case: Mapping[str, Any], design: Mapping[str, Any] | None) -> list[Report]:
    """Hard distance rows (pin-proximity, decouple, relative-placement) of the checked board that do not pass,
    with whether both parts are free (the placer only pulls such a pair together and cannot hold it)."""
    fixed = {c['reference'] for c in (design or {}).get('components', []) if c['domain']['kind'] == 'Fixed'}
    slots = {
        r for cell in json.loads((design or {}).get('intent_json') or '{}').get('cells', []) for r in cell['slots']
    }
    rows = []
    for r in ((case.get('retained') or {}).get('check') or {}).get('blocking_requirements', []):
        if r.get('check') not in ('pin-proximity', 'decouple', 'relative-placement'):
            continue
        ev = r.get('evidence') or {}
        parts = [str(ev.get(k, '')).rpartition('.')[0] or str(ev.get(k, '')) for k in ('a', 'b')]
        loose = all(p and p not in fixed and p not in slots for p in parts)
        mm = (ev.get('distance_nm') or 0) / 1e6
        rows.append(dict(id=r['id'], text=f'{r["id"]}: {ev.get("b")} {mm:.2f} mm from {ev.get("a")} (limit '
                         f'{(ev.get("maximum_nm") or 0) / 1e6:g} mm)' + (' - both parts free: placement only pulls them '
                         'together; a cell slot or a fixed anchor holds it' if loose else ''),
                         loose=loose, source='case.json retained.check.blocking_requirements'))  # fmt: skip
    return rows


def _pad_index(layout: Layout, ref: str, number: str, pos: Mapping[str, float]) -> int | None:
    """The design pad REF.N nearest to the reported position (pads may share a number)."""
    best = None
    for i, pad in enumerate(layout.design['pads']):
        if pad['number'] == number and layout.refs[pad['component']] == ref:
            d = abs(layout.pads[i][0] - pos.get('x', 0)) + abs(layout.pads[i][1] - pos.get('y', 0))
            if best is None or d < best[0]:
                best = (d, i)
    return best[1] if best else None


def _short_front(rows: Sequence[Mapping[str, Any]], limit: int = 4) -> list[Report]:
    """The nearest items in front of a pad, one per name, without the parts whose pads are already listed."""
    seen, out = set(), []
    for r in rows:
        name = r.get('name') or r.get('net')
        key = (r['what'], name.split('.')[0] if r['what'] == 'pad' else name)
        part_key = ('part', name.split('.')[0])
        if key in seen or (r['what'] == 'pad' and part_key in seen):
            continue
        seen.add(key)
        out.append(dict(r))
        if len(out) == limit:
            break
    return out


def routing_failures(case: Mapping[str, Any]) -> dict:
    """{pad: {attempts, kinds, last, blocking_nets}} from the final native routing record's failure rows."""
    retained = case.get('retained') or {}
    detailed = (retained.get('native') or {}).get('detailed') or {}
    by_pad = defaultdict(lambda: dict(attempts=0, kinds=Counter(), last=None, blocking=Counter()))
    for f in detailed.get('failures', []):
        row = by_pad[f.get('pad')]
        row['attempts'] += 1
        row['kinds'][f.get('kind')] += 1
        row['last'] = f.get('last_maze_outcome') or row['last']
        row['blocking'].update(f.get('blocker_nets', []))
    return {
        pad: dict(attempts=r['attempts'], kinds=dict(r['kinds']), last=r['last'],
                  blocking_nets=[n for n, _ in r['blocking'].most_common(4)])
        for pad, r in by_pad.items()
    }  # fmt: skip


def _walk_keys(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj[:4]:
            yield from _walk_keys(v)


def _per_part_rejections(placement: Mapping[str, Any]) -> dict:
    """Per-part rejected poses when the placement record has them (any dict of counts under a key naming
    rejections per part), else {}."""
    for key, value in _walk_items(placement):
        if (
            'reject' in key
            and isinstance(value, dict)
            and value
            and all(isinstance(v, (int, float)) for v in value.values())
        ):
            return value
    return {}


def _walk_items(obj: Any, depth: int = 0) -> Iterable[tuple[str, Any]]:
    if isinstance(obj, dict) and depth < 4:
        for k, v in obj.items():
            yield k, v
            yield from _walk_items(v, depth + 1)


def stuck_pad_blockers(
    library: Path | None, bundle: Path, retained: Mapping[str, Any], reach_mm: float = 2.5
) -> list[Report]:
    """The free or owned parts (not fixed, not cell members) standing within reach_mm in front of a stuck pad (one
    of the KiCad check's open ends with no copper of its own net) on a checked state: {component, part, pads}.
    What escape feedback puts a halo on."""
    from pcbdc.engine import open_database

    drc = _load(Path((retained.get('check') or {}).get('raw_report') or '')) or {}
    with open_database(bundle, native_library=library) as db, db.candidate(retained['checkpoint']) as c:
        layout = Layout.from_candidate(c)
    return movable_blockers(layout, drc, reach_mm)


def movable_blockers(layout: Layout, drc: Mapping[str, Any], reach_mm: float = 2.5) -> list[Report]:
    """stuck_pad_blockers on a layout and a KiCad report."""
    found = {}
    for row in open_rows(drc, layout, {}):
        for end in row['ends']:
            if end.get('copper') != 0 or 'index' not in end:
                continue
            for item in layout.corridor(end['index']):
                if item['what'] == 'part' and item['kind'] in ('free', 'owned') and item['out'] <= reach_mm:
                    part = layout.refs.index(item['name'])
                    found.setdefault(part, dict(component=part, part=item['name'], pads=[]))['pads'].append(end['pad'])
    return sorted(found.values(), key=lambda r: r['part'])


def place_facts(run: Path, board: str, row: Mapping[str, Any]) -> Report:
    """A placement-only seed: status, failure, distance misses and cell report."""
    misses = [r for r in row.get('rows', []) if not r[3]]
    facts = dict(seed=row.get('seed'), status=row.get('status'), opens=None, minutes=None, rounds=[], open_rows=[],
                 error=row.get('failure') or None, missing=[], stages=[], early=[],
                 distance_misses=[dict(id=r[0], mm=round(r[1], 2), limit=r[2]) for r in misses][:8])  # fmt: skip
    if row.get('placement'):
        facts['stages'] = [placement_limit(dict(placement=row['placement']))]
    design = _load(run / 'bundles' / board / 'design.json')
    scene = row.get('scene')
    facts['_layout'] = Layout.from_records(design, scene) if design and scene else None
    facts['early'] = early_warnings(run, row, design, facts['_layout'])
    return facts


# ---- Part 4: stage limits ----


def stage_limits(case: Mapping[str, Any]) -> list[Report]:
    """One row per stage that ran: {stage, seconds, limit, stopped (work|time|plateau|done|failed), share (of the
    case's time), why (where the time went), more_helps (True / False / None), knob (the option that raises its
    allotment), source}."""
    rows = [placement_limit(case), fanout_limit(case), finish_limit(case), kicad_limit(case)]
    rows = [r for r in rows if r]
    total = (case.get('timing') or {}).get('total') or case.get('case_wall_s') or sum(r['seconds'] for r in rows) or 1
    for r in rows:
        r['share'] = round(r['seconds'] / total, 2)
    return rows


def placement_limit(case: Mapping[str, Any]) -> Report | None:
    """Placement: the annealing budget (moves, time), the starts that found no legal pose, the share of poses
    rejected for geometry, cluster and cell refusals."""
    p = case.get('placement')
    if not p:
        return None
    joint = p.get('joint') or {}
    anneal = joint.get('anneal') or {}
    starts = joint.get('starts') or []
    failed = [s.get('failure', '').rpartition(':')[2] or s.get('failure') for s in starts if not s.get('legal')]
    tested, rejected = p.get('poses_tested') or 0, p.get('geometry_rejections') or 0
    if anneal.get('time_fallback_hit'):
        stopped = 'time'
    elif anneal.get('stalled_early_stop'):
        stopped = 'plateau'
    elif anneal.get('move_budget') and (anneal.get('moves') or 0) >= anneal['move_budget']:
        stopped = 'work'
    else:
        stopped = 'done' if p.get('status') == 'native-legalized' else 'failed'
    why = []
    if anneal:
        why.append(f'{(anneal.get("moves") or 0) / 1e6:.1f} M annealing moves of {(anneal.get("move_budget") or 0) / 1e6:.1f} M '
                   f'in {anneal.get("seconds", 0):.0f} s (time limit {anneal.get("budget_s", "?")} s)')  # fmt: skip
    if starts:
        names = Counter(failed)
        why.append(f'{len(starts) - len(failed)} of {len(starts)} starts legal'
                   + (': no legal pose for ' + ', '.join(f'{n}' + (f' x{k}' if k > 1 else '') for n, k in names.items())
                      if failed else ''))  # fmt: skip
    if tested:
        why.append(f'{100 * rejected / tested:.0f} % of {tested / 1e6:.1f} M poses rejected for geometry')
    clusters = (p.get('continuous') or {}).get('clusters') or {}
    if clusters.get('fallback'):
        top = sorted((clusters.get('fallback_why') or {}).items(), key=lambda kv: -kv[1])[:3]
        why.append(f'{clusters["fallback"]} cluster slots refused (' + ', '.join(f'{k} {v}' for k, v in top) + ')')
    per_part = _per_part_rejections(p)
    if per_part:
        top = sorted(per_part.items(), key=lambda kv: -kv[1])[:3]
        why.append('most rejected: ' + ', '.join(f'{k} {v}' for k, v in top))
    # More moves help only when every start was legal and the search did not stop on its own.
    more = None if stopped != 'work' else (False if failed else None)
    cause = 'starts fail with no legal pose: a crowded window or distance rule, not too few moves' if failed else ''
    return dict(stage='placement', seconds=round(case.get('placement_s') or p.get('elapsed_s') or 0, 1),
                limit=f'{(anneal.get("move_budget") or 0) / 1e6:.1f} M moves / {anneal.get("budget_s", "?")} s',
                stopped=stopped, why=why, more_helps=more, cause=cause, failed_starts=failed,
                knob='--budget-scale placement=2', source='case.json placement.joint')  # fmt: skip


def fanout_limit(case: Mapping[str, Any]) -> Report | None:
    """Fan-out trial: plans tried and time per plan; whether the kept plan has more conflicts than the base."""
    ft = case.get('fanout_trial')
    if not ft:
        return None
    base, joint = ft.get('base') or {}, ft.get('all') or {}
    groups = (ft.get('fallback') or {}).get('plans') or 0
    plans = 2 + (ft.get('reseeded') or 0) + groups
    seconds = ft.get('seconds') or 0
    budget = (ft.get('fallback') or {}).get('budget_s')
    worse = bool(joint.get('kept')) and _rank(joint) > _rank(base)
    why = [f'{plans} plans (base, all sides{", " + str(ft.get("reseeded")) + " reseeds" if ft.get("reseeded") else ""}'
           f'{", " + str(groups) + " side groups" if groups else ""}) at {seconds / max(plans, 1):.0f} s per plan',
           f'base plan {base.get("conflicts")} conflicts / {base.get("unplanned")} unplanned; '
           f'all sides {joint.get("conflicts")} / {joint.get("unplanned")}, '
           + ('kept' if joint.get('kept') else 'rejected')]  # fmt: skip
    untested = (ft.get('fallback') or {}).get('untested_sides') or 0
    stopped = 'time' if untested else 'done'
    return dict(stage='fan-out trial', seconds=round(seconds, 1), limit=f'{budget} s for side groups' if budget else '',
                stopped=stopped, why=why, more_helps=True if untested else None, worse_kept=worse,
                cause='',
                knob='--fanout-trial-seconds N', source='case.json fanout_trial')  # fmt: skip


def _rank(plan: Mapping[str, Any]) -> tuple:
    return (plan.get('unplanned') or 0, plan.get('conflicts') or 0)


def finish_limit(case: Mapping[str, Any]) -> Report | None:
    """Finish: the global plan's stop, the negotiated rounds (opens before and after each), the routing search
    budget, and whether the last round still removed opens."""
    row = iteration(case, 'fresh-source-finish')
    if not row:
        return None
    op, native = row.get('operation') or {}, row.get('native') or {}
    plan = op.get('global_report') or {}
    rounds = op.get('rounds') or []
    trail = [r.get('signal_unresolved_before') for r in rounds[:1]] + [r.get('signal_unresolved_after') for r in rounds]
    improving = len(trail) >= 2 and None not in trail[-2:] and trail[-1] < trail[-2] and trail[-1] > 0
    termination = native.get('termination') or ''
    stopped = (
        'work' if 'budget' in termination else 'time' if 'deadline' in termination or 'time' in termination else 'done'
    )
    budget = op.get('budget') or {}
    why = [
        f'global plan {plan.get("termination", "?")} after {plan.get("iterations_completed", "?")} iterations, '
        f'{plan.get("conflicting_nets", "?")} conflicting nets, {plan.get("unplanned_connections", "?")} unplanned'
    ]
    if trail:
        why.append('opens by round ' + ' -> '.join(str(t) for t in trail)
                   + (' (still falling)' if improving else ' (flat at the end)' if trail[-1] else ''))  # fmt: skip
    detailed = native.get('detailed') or {}
    spent = {k: v for k, v in (detailed.get('nested_timing_s') or {}).items() if v >= 1}
    if spent:
        why.append('time: ' + ', '.join(f'{k} {v:.0f} s' for k, v in spent.items()))
    if detailed.get('coupled_repair_trials') is not None:
        why.append(
            f'{detailed["coupled_repair_trials"]} repair transactions, {detailed.get("coupled_repair_commits", 0)} kept'
        )
    more = improving
    knob = '--budget-scale finish=2' if stopped == 'work' else '--negotiated-rounds N (more re-plan rounds; up to 6)'
    left = trail[-1] if trail else None
    cause = '' if improving or not left else 'the last round removed no open: the rest are blocked, not short of search'
    return dict(stage='finish', seconds=round(op.get('native_call_s') or native.get('elapsed_s') or 0, 1),
                limit=f'{budget.get("expansions", 0) / 1e6:g} M expansions / {budget.get("seconds", "?")} s',
                stopped=stopped, termination=termination, why=why, more_helps=more, cause=cause,
                plan_termination=plan.get('termination'),
                knob=knob, source='case.json iterations[fresh-source-finish]')  # fmt: skip


def kicad_limit(case: Mapping[str, Any]) -> Report | None:
    row = iteration(case, 'final-kicad')
    check = row.get('check') or {}
    if not row:
        return None
    return dict(stage='KiCad check', seconds=round(row.get('kicad_review_s') or check.get('drc_s') or 0, 1), limit='',
                stopped='done', why=[f'DRC {check.get("drc_s", 0):.0f} s, {check.get("warnings", 0)} warnings'],
                more_helps=None, cause='', knob='', source='case.json iterations[final-kicad]')  # fmt: skip


# ---- Part 5: early warnings ----


def readiness_rows(design: Mapping[str, Any]) -> list[Report]:
    """The compile-level findings of the design (intent.layout_readiness), errors and warnings first."""
    order = dict(error=0, warning=1, note=2)
    rows = sorted(layout_readiness(design), key=lambda r: order.get(r['severity'], 3))
    return [dict(r, when='compile', source='design.json') for r in rows]


def early_warnings(run: Path, case: Mapping[str, Any], design: Mapping[str, Any] | None,
                   layout: Layout | None) -> list[Report]:  # fmt: skip
    """What was knowable before routing: members off their slot, cell copper that placement left blocked (with the
    part that blocks it), and the refused cell slots the placer names."""
    rows = []
    joint = (case.get('placement') or {}).get('joint') or {}
    clusters = ((case.get('placement') or {}).get('continuous') or {}).get('clusters') or {}
    said = list((joint.get('cells') or {}).get('refusals') or []) + list(clusters.get('fallback_examples') or [])
    for owner, ref, mm in case.get('cell_slots_off') or []:
        reasons = sorted({t.split(': ', 1)[1] for t in said if t.startswith(ref + ' @') and ': ' in t})
        rows.append(dict(when='placement', kind='slot-off', part=ref, owner=owner, mm=mm, reasons=reasons,
                         text=f'{ref} is off its slot in the {owner} cell'
                         + (' (placer: ' + '; '.join(reasons[:3]) + ')' if reasons else ''),
                         source='case.json cell_slots_off, placement.joint.cells.refusals'))  # fmt: skip
    copper = case.get('cell_copper') or {}
    if copper.get('authored_refused'):
        blockers = cell_copper_blockers(layout) if layout is not None else []
        rows.append(dict(when='placement', kind='cell-copper', refused=copper['authored_refused'], blockers=blockers,
                         text=f'{copper["authored_refused"]} pieces of cell copper refused'
                         + (': blocked by ' + ', '.join(f'{b["part"]} ({b["owner"]} cell, {b["what"]})' for b in blockers[:4])
                            if blockers else ''),
                         source='case.json cell_copper + design cells at the placed poses'))  # fmt: skip
    return rows


def cell_copper_blockers(layout: Layout) -> list[Report]:
    """Pieces of declared cell copper (vias and track ends, at the placed owner's pose) that meet a pad of another
    net within the clearance: {owner, what (via or track at x, y), net, part, pad}. Rebuilt from the design and the
    poses, so it also explains runs that only counted the refusals."""
    design = layout.design
    intent = json.loads(design.get('intent_json') or '{}')
    clearance = design['rules'].get('clearance_nm', 127_000) / 1e6
    number = {r: i for i, r in enumerate(layout.refs)}
    found = []
    for cell in intent.get('cells', []):
        owner = number.get(cell['owner'])
        if owner is None:
            continue
        x, y, degrees, bottom = layout.poses[owner]
        pieces = [(v['net'], v['at'], v['diameter_nm'] / 2e6, 'via') for v in cell.get('vias', [])]
        pieces += [(t['net'], p, t['width_nm'] / 2e6, 'track') for t in cell.get('tracks', []) for p in t['points']]
        for net, (lx, ly), radius, what in pieces:
            from pcbdc.pressure import _rotate

            dx, dy = _rotate((-lx if bottom else lx) / 1e6, ly / 1e6, degrees)
            px, py = x + dx, y + dy
            for pad, box in enumerate(layout.pad_boxes):
                if layout.net_name(layout.pad_net[pad]) == net or layout.pad_part[pad] == owner:
                    continue
                gx, gy = max(box[0] - px, 0, px - box[2]), max(box[1] - py, 0, py - box[3])
                if (gx * gx + gy * gy) ** 0.5 < radius + clearance:
                    part = layout.pad_part[pad]
                    found.append(dict(owner=cell['owner'], what=f'{what} at ({px:.2f}, {py:.2f})', net=net,
                                      part=layout.refs[part], pad=layout.pad_name(pad), kind=layout.kind(part, owner)))  # fmt: skip
                    break
    unique = {}
    for row in found:
        unique.setdefault((row['part'], row['what']), row)
    return list(unique.values())


# ---- Part 6: across seeds ----


def summarise_board(run: Path, board: str, cases: Sequence[Mapping[str, Any]], records: Mapping[str, Any], *,
                    pressure: bool = True) -> Report:  # fmt: skip
    """The summary of one board: seeds, recurring opens and blockers, stage limits, early warnings, pressure,
    actions and its headline."""
    seeds = [seed_facts(run, board, c) for c in cases]
    design = None
    for c in cases:
        design = design_of(run, c, board) if not c.get('_place') else _load(run / 'bundles' / board / 'design.json')
        if design:
            break
    readiness = readiness_rows(design) if design else []
    recurring = recurring_opens(seeds)
    unplanned = {
        (u['net'], end): u['outcome'] for sd in seeds for u in sd.get('unplanned', []) for end in (u['a'], u['b'])
    }
    for g in recurring:
        if (g['net'], g['pad']) in unplanned:
            g['why'] += f'; the global plan left it unplanned ({unplanned[(g["net"], g["pad"])]})'
    blockers = recurring_blockers(seeds)
    pressure_rows = board_pressure(seeds) if pressure else {}
    options = records.get('report', {}).get('options') or {}
    summary = dict(
        board=board,
        seeds=[_public(s) for s in seeds],
        opens=[s['opens'] for s in seeds],
        recurring=recurring,
        blockers=blockers,
        readiness=readiness,
        pressure=pressure_rows,
        couplings=couplings(cases, records, design),
        missing=sorted({m for s in seeds for m in s['missing']}),
    )
    summary['actions'] = next_actions(summary, seeds, options)
    summary['headline'] = board_headline(summary, seeds)
    return summary


def _public(seed: Mapping[str, Any]) -> Report:
    return {k: v for k, v in seed.items() if not k.startswith('_')}


def recurring_opens(seeds: Sequence[Mapping[str, Any]]) -> list[Report]:
    """Opens grouped by their package pad (or net when no pad is known), most seeds first: {key, net, pad, side,
    left, seeds, at, front (the nearest seed's blockers), attempts}."""
    groups = {}
    for s in seeds:
        for row in s['open_rows']:
            pads = [e for e in row['ends'] if 'pad' in e]
            stuck = sorted((e for e in pads if e.get('copper') == 0), key=lambda e: -e.get('part_pads', 0))
            main = stuck[0] if stuck else (pads[0] if pads else None)  # the largest part's stuck pad first
            key = main['pad'] if main else row['net']
            g = groups.setdefault(key, dict(key=key, net=row['net'], pad=main and main['pad'], side=main and main.get('side'),
                                            at=main and main['at'], left=Counter(), seeds=[], front=None, attempts=None,
                                            why=row['why']))  # fmt: skip
            g['seeds'].append(s['seed'])
            g['left'][row['left']] += 1
            g['wrong'] = bool(main and main.get('wrong'))
            for other in stuck[1:]:
                g.setdefault('also', {}).setdefault(other['pad'], _short_front(other.get('front') or [], 2))
            if main and main.get('front') and g['front'] is None:
                g['front'] = main['front']
            if row['attempts'] and g['attempts'] is None:
                g['attempts'] = row['attempts'][0]
    rows = sorted(groups.values(), key=lambda g: (-len(g['seeds']), g['key'] or ''))
    for g in rows:
        g['left'] = g['left'].most_common(1)[0][0]
    return rows


def recurring_blockers(seeds: Sequence[Mapping[str, Any]]) -> list[Report]:
    """Parts that stand in front of a stuck pad (within 2.5 mm), by how many stuck pads they block over all seeds:
    {part, kind, pads (REF.N of the stuck pads), seeds, nearest_mm}. Cell members of the pad's own owner and fixed
    parts are listed too, with their kind: only a free or owned part may move automatically."""
    found = {}
    for s in seeds:
        for row in s['open_rows']:
            for end in row['ends']:
                for item in end.get('front') or []:
                    if item['what'] != 'part' or item['out'] > 2.5:
                        continue
                    b = found.setdefault(item['name'], dict(part=item['name'], kind=item['kind'], pads=set(), seeds=set(),
                                                             nearest_mm=item['out']))  # fmt: skip
                    b['pads'].add(end['pad'])
                    b['seeds'].add(s['seed'])
                    b['nearest_mm'] = min(b['nearest_mm'], item['out'])
    rows = [dict(b, pads=sorted(b['pads']), seeds=sorted(b['seeds'])) for b in found.values()]
    rows.sort(key=lambda b: (-len(b['seeds']), -len(b['pads']), b['part']))
    return rows


def board_pressure(seeds: Sequence[Mapping[str, Any]]) -> Report:
    """Layout measures of the board: the grids and package sides of the first seed with a layout, with the opens
    of every seed counted per cell and per package side (pad sides of the stuck or open package ends)."""
    layout = next((s['_layout'] for s in seeds if s.get('_layout') is not None), None)
    if layout is None:
        return {}
    opens = [tuple(e['at']) for s in seeds for row in s['open_rows'] for e in row['ends'][:1]]
    found = measure(layout, opens)
    at_side = Counter()
    for s in seeds:
        for row in s['open_rows']:
            for e in row['ends']:
                if e.get('package') and e.get('side'):
                    at_side[(e['pad'].rpartition('.')[0], e['side'])] += 1
    for side in found['sides']:
        side['opens'] = at_side.get((side['part'], side['side']), 0)
    found['_picture'] = (layout, opens)
    return found


def couplings(
    cases: Sequence[Mapping[str, Any]], records: Mapping[str, Any], design: Mapping[str, Any] | None
) -> list[str]:
    """What makes a board's result depend on what else ran with it: engine options that differ between its cases
    at their start (recorded as engine_options), and hard-width nets the run set that this board does not declare."""
    found = []
    snapshots = [c.get('engine_options') for c in cases if c.get('engine_options') is not None]
    if len(snapshots) > 1:
        # The layout profile is a file per seed (profiles/<board>-seed-N.json); every other option should agree.
        keys = sorted({k for s in snapshots for k in s if k != 'layout_profile'
                       and len({json.dumps(x.get(k)) for x in snapshots}) > 1})  # fmt: skip
        if keys:
            found.append('engine options differ between seeds at their start: ' + ', '.join(keys[:8]))
    hard = records.get('report', {}).get('hard_width_nets') or []
    if isinstance(hard, dict):  # per board since the runs that set them per case
        hard = []
    if hard and design is not None:
        own = {i['net'] for i in json.loads(design.get('intent_json') or '{}').get('power_widths', [])}
        foreign = sorted(set(hard) - own)
        if foreign:
            found.append('hard power widths of other boards in this run apply to nets of the same name here: '
                         + ', '.join(foreign[:6]))  # fmt: skip
    return found


def next_actions(
    summary: Mapping[str, Any], seeds: Sequence[Mapping[str, Any]], options: Mapping[str, Any]
) -> list[Report]:
    """The smallest next actions, most effect first: {kind: 'auto' (an option that keeps the design's intent) |
    'source' (a change to make in the board) | 'budget', text, because, command}. Order: certain compile-level
    failures, automatic options, source changes that remove opens, then those that only save placement work."""
    from pcbdc.flow import Recipe

    known = {f.name for f in fields(Recipe)}
    actions = []
    for r in summary['readiness']:
        if r['severity'] == 'error':
            actions.append(
                dict(
                    kind='source',
                    short='Fix source',
                    text=r['text'],
                    because='compile-level finding: certain to fail',
                    rank=0,
                )
            )
    hard = Counter((r['id'], r['status']) for s in seeds for r in s.get('hard_rows', []))
    if hard:
        ids = ', '.join(f'{i} ({st})' for (i, st), _ in hard.most_common(4))
        actions.append(dict(kind='source', short='Fix requirements', text=f'{len(hard)} hard requirement(s) do not pass '
                            f'on the checked boards: {ids}{" and more" if len(hard) > 4 else ""}; no seed is finished '
                            'until they pass (fix the circuit or its declaration) or are reviewed',
                            because='the KiCad check lists them as blocking', rank=0))  # fmt: skip
    failed = Counter(
        n for s in seeds for st in s['stages'] if st['stage'] == 'placement' for n in st.get('failed_starts', [])
    )
    if failed:
        names = ', '.join(f'{n} ({k} starts)' for n, k in failed.most_common(3))
        linked = [
            r for r in summary['readiness'] if r['check'] == 'window-fill' and any(n in r['text'] for n in failed)
        ]
        actions.append(dict(kind='source', short='Widen window', text=f'give {names} more room: ' + (linked[0]['text'] if linked else
                            'widen its window or the distance rule that holds it'),
                            because='placement starts found no legal pose for it', rank=5))  # fmt: skip
    movable = [b for b in summary['blockers'] if b['kind'] in ('free', 'owned')]
    if movable:
        b = movable[0]
        flag = 'escape_feedback' in known and not options.get('escape_feedback')
        if flag:
            actions.append(dict(kind='auto', text='--escape-feedback 1: re-place the free parts found in front of stuck '
                                'pads with a halo, keep the round only if opens fall',
                                because=f'{len(movable)} free part(s) stand in front of stuck pads', command='--escape-feedback 1',
                                rank=4))  # fmt: skip
        actions.append(dict(kind='source', short=f'Move {b["part"]}', text=f'keep {b["part"]} out of the front of {", ".join(b["pads"][:3])}: give it a '
                            'window beside, not in front of, those pads, or a slot in their package\'s cell',
                            because=f'it stands {b["nearest_mm"]} mm in front of {len(b["pads"])} stuck pad(s) on seeds '
                            f'{_seeds(b["seeds"])}', rank=3))  # fmt: skip
    stuck = [g for g in summary['recurring'] if g['left'] == 'fan-out']
    wrong = [g for g in stuck if g.get('wrong')]
    if len(wrong) >= 2 or (wrong and len(wrong) * 2 >= len(stuck)):
        actions.append(dict(kind='source', short='Swap pins', text=f'{len(wrong)} of {len(stuck)} stuck package pads leave on '
                            f'the side away from the rest of their net ({", ".join(g["pad"] for g in wrong[:4])}): give '
                            'those signals pins that face their destination (a pin-swap group), or move or turn the part '
                            'they go to', because='pads leaving on the wrong side are stuck about three times as often',
                            rank=3))  # fmt: skip
    copper = [w for s in seeds for w in s['early'] if w['kind'] == 'cell-copper' and w.get('blockers')]
    if copper:
        parts = Counter(b['part'] for w in copper for b in w['blockers'])
        top = ', '.join(f'{p} ({k} seeds)' for p, k in parts.most_common(3))
        actions.append(dict(kind='source', short=f'Move {parts.most_common(1)[0][0]}', text=f'keep {top} off the cell copper they sit on (narrow their windows, or '
                            'make them cell members)', because='cell copper refused at the placed poses', rank=3))  # fmt: skip
    off = Counter((w['part'], w['owner']) for s in seeds for w in s['early'] if w['kind'] == 'slot-off')
    always = [(p, o) for (p, o), k in off.items() if k == len(seeds) and len(seeds) > 1]
    if always:
        p, o = always[0]
        touch = [r for r in summary['readiness'] if r['check'] == 'cell-slot' and p in r['text']]
        actions.append(dict(kind='source', short='Move slot', text=f'move the slot of {p} in the {o} cell: ' + (touch[0]['text'] if touch else
                            'the placer refuses it on every seed'), because=f'{p} is off its slot on every seed', rank=6))  # fmt: skip
    for r in summary['readiness']:
        if r['check'] == 'net-width' and any(r['id'].endswith(g['net'] or '?') for g in summary['recurring']):
            actions.append(dict(kind='source', short='Neck net', text=r['text'], because='that net has opens', rank=4))
    for st in (st for s in seeds for st in s['stages']):
        if st.get('more_helps') and st.get('knob'):
            actions.append(dict(kind='budget', text=f'{st["stage"]} stopped on its limit while still improving: '
                                f'{st["knob"]}', because='; '.join(st['why'][:2]), command=st['knob'].split(' (')[0],
                                rank=4))  # fmt: skip
            break
    unique, seen = [], set()
    for a in actions:
        if a['text'] not in seen:
            seen.add(a['text'])
            unique.append(a)
    unique.sort(key=lambda a: a.pop('rank'))
    return unique[: LIMITS['actions']]


def _seeds(seeds: Iterable[Any]) -> str:
    return ' '.join(f's{s}' for s in sorted(set(seeds)))


# ---- Part 7: text ----


def board_headline(summary: Mapping[str, Any], seeds: Sequence[Mapping[str, Any]]) -> str:
    """The one-line progress field of a board: `Status: ... | Stage: ... | Next: ... | Goal: Zero opens`."""
    opens = [s['opens'] for s in seeds if s['opens'] is not None]
    if not opens:
        failed = any(s['status'] in ('operation-failed',) or s['error'] for s in seeds)
        placed = [s for s in seeds if s['status'] == 'native-legalized']
        status = 'Placed' if placed and not failed else 'Failed'
        stage = 'Placement'
    else:
        blocked = any(s.get('hard_rows') for s in seeds if s['opens'] == 0)
        status = 'Partial' if max(opens) or len(opens) != len(seeds) else 'Blocked' if blocked else 'Complete'
        left = Counter(g['left'] for g in summary['recurring'])
        # The stage that left the most opens; on a tie the earlier one, where a fix acts first.
        stage = min(left, key=lambda k: (-left[k], k != 'fan-out')).capitalize() if left else 'Routing'
        if status == 'Blocked':
            stage = 'Check'
    first = summary['actions'][0] if summary['actions'] else None
    step = (
        _two_words(first) if first else ('Nothing' if status == 'Complete' and opens and max(opens) == 0 else 'Review')
    )
    return f'Status: {status} | Stage: {stage} | Next: {step} | Goal: {GOAL}'


def _two_words(action: Mapping[str, Any]) -> str:
    if action.get('short'):
        return action['short']
    text = action['text']
    m = re.match(r'(keep|give|move|widen|declare) (\S+)', text)
    if action.get('command'):
        return action['command'].split()[0].lstrip('-').replace('-', ' ').capitalize()
    if m:
        return f'{m.group(1).capitalize()} {m.group(2).rstrip(":,")}'
    return ' '.join(text.split()[:2]).rstrip(':,').capitalize()


def run_headline(boards: Mapping[str, Any]) -> str:
    """The headline of a run: the worst board's."""
    rank = dict(Failed=0, Partial=1, Placed=2, Complete=3)
    if not boards:
        return f'Status: Empty | Stage: Run | Next: Check run | Goal: {GOAL}'
    worst = min(boards.values(), key=lambda b: rank.get(b['headline'].split('|')[0].split(':')[1].strip(), 9))
    return worst['headline']


def compact_lines(summary: Mapping[str, Any]) -> list[str]:
    """What a run prints at its end: the headline, then one line per board with its opens per seed."""
    lines = [summary['headline']]
    for name, b in summary['boards'].items():
        opens = '/'.join('-' if o is None else str(o) for o in b['opens'])
        hard = [len(s.get('hard_rows') or []) for s in b['seeds']]
        if any(hard):
            opens += f'; HARD ROWS NOT PASSING {"/".join(map(str, hard))}'
        top = b['recurring'][0] if b['recurring'] else None
        lines.append(f'{name}: opens {opens}' + (f'; most frequent {top["key"]} ({top["net"]}) on {len(top["seeds"])} seeds'
                                                if top else '') + (f'; next: {b["actions"][0]["text"][:90]}' if b['actions'] else ''))  # fmt: skip
    return lines


def markdown(summary: Mapping[str, Any]) -> list[str]:
    """summary.md: the headline, then per board seeds, opens, time, early warnings, pressure and actions, each
    section capped (LIMITS), with a key to the record names at the end."""
    lines = [f'# Run summary: {Path(summary["run"]).name}', '', summary['headline'], '']
    for name, b in summary['boards'].items():
        part = board_markdown(name, b)
        if len(part) > LIMITS['board_lines']:
            part = part[: LIMITS['board_lines'] - 1] + ['(cut: see summary.json)']
        lines += part + ['']
    if len(lines) > LIMITS['total_lines']:
        lines = lines[: LIMITS['total_lines'] - 1] + ['(cut: see summary.json)']
    if summary['missing']:
        lines.append('Not recorded: ' + '; '.join(summary['missing']))
    lines.append('Records: ' + '; '.join(f'{k} = {v.split(":")[0]}' for k, v in SOURCES.items()))
    return lines


def seed_order(seed: Mapping[str, Any]) -> tuple:
    """How seeds rank: fewest opens, then the fewest failing hard rows (none before any), then the lowest route-quality
    score (audits.route_quality; a seed without one ranks last among equals)."""
    quality = seed.get('quality') or {}
    return seed['opens'], len(seed.get('hard_rows') or ()), quality.get('score', float('inf'))


def quality_facts(quality: Mapping[str, Any] | None) -> Report | None:
    """The one-line numbers of a seed from its route_quality: score, the net with the worst detour, share of all
    measured track at its preferred width, and the sums of width steps, narrow_far_mm and between_pads."""
    if not quality or 'nets' not in quality:
        return None
    nets = quality['nets']
    length = sum(r['length_mm'] for r in nets.values())
    worst = quality.get('worst')
    return dict(
        score=quality['score'],
        worst_net=worst,
        worst_detour=nets[worst]['detour'] if worst else None,
        signal_excess_mm=quality.get('signal_excess_mm'),  # None: measured before signals were counted
        worst_signal=quality.get('worst_signal'),
        wide_share=sum(r['length_mm'] * (r['wide_share'] or 0) for r in nets.values()) / length if length else None,
        width_steps=sum(r['width_steps'] for r in nets.values()),
        narrow_far_mm=round(sum(r['narrow_far_mm'] for r in nets.values()), 1),
        between_pads=sum(r['between_pads'] for r in nets.values()),
    )


def _signal_detours(q: Mapping[str, Any]) -> str:
    excess = q.get('signal_excess_mm')
    if excess is None:
        return '-'
    return f'{excess:.1f} mm (worst {q["worst_signal"]})' if excess else 'none'


def quality_lines(seeds: Sequence[Mapping[str, Any]]) -> list[str]:
    """The route-quality table of a board, one line per seed that has the measurement (none: no lines)."""
    rows = [s for s in seeds if s.get('quality')]
    if not rows:
        return []
    lines = ['Route quality (score; worst detour; share at preferred width; width steps; narrow in the open; '
             'passages between pads; signal detours) [check]:']  # fmt: skip
    for s in rows:
        q = s['quality']
        detour = f'{q["worst_net"]} {q["worst_detour"]:.2f}x' if q['worst_detour'] is not None else '-'
        share = f'{100 * q["wide_share"]:.0f} %' if q['wide_share'] is not None else '-'
        lines.append(f'- s{s["seed"]}: {q["score"]:.1f}; {detour}; {share}; {q["width_steps"]}; '
                     f'{q["narrow_far_mm"]:.1f} mm; {q["between_pads"]}; {_signal_detours(q)}')  # fmt: skip
    return lines


def board_markdown(name: str, b: Mapping[str, Any]) -> list[str]:
    seeds = b['seeds']
    lines = [f'## {name}', b['headline']]
    opens = [s['opens'] for s in seeds]
    if any(o is not None for o in opens):
        best = min((s for s in seeds if s['opens'] is not None), key=seed_order)
        lines.append(f'Seeds {" ".join(str(s["seed"]) for s in seeds)}: opens {"/".join(str(o) for o in opens)} '
                     f'(best s{best["seed"]}); {_minutes(seeds)} per seed [case]')  # fmt: skip
    lines += quality_lines(seeds)
    lines += critical_net_lines(seeds)
    hard = Counter((r['id'], r['status']) for s in seeds for r in s.get('hard_rows', []))
    if hard:
        clean = [s['seed'] for s in seeds if s['opens'] == 0 and s.get('hard_rows')]
        lines.append(f'**Hard requirements not passing** on {sum(1 for s in seeds if s.get("hard_rows"))} of {len(seeds)} '
                     f'seeds' + (f' (also on the zero-open seeds {_seeds(clean)}: those are not finished)' if clean else '')
                     + ': ' + '; '.join(f'{i} {st} x{k}' for (i, st), k in hard.most_common(6)) + ' [check]')  # fmt: skip
    for s in seeds:
        if s.get('error'):
            lines.append(f'- s{s["seed"]} {s["status"]}: {s["error"][:150]} [case]')
        if s.get('distance_misses'):
            lines.append(
                f'- s{s["seed"]} distance misses: '
                + ', '.join(f'{m["id"]} {m["mm"]}/{m["limit"]:g} mm' for m in s['distance_misses'][:4])
            )
    if b['actions']:
        lines.append('Next actions:')
        for k, a in enumerate(b['actions'], 1):
            mark = dict(auto='automatic', source='source change', budget='budget')[a['kind']]
            lines.append(f'{k}. ({mark}) {a["text"]} - because {a["because"]}')
    if b['recurring']:
        lines.append('Opens, most seeds first [drc, scene]:')
        for g in b['recurring'][: LIMITS['opens']]:
            lines.append('- ' + open_text(g))
        if len(b['recurring']) > LIMITS['opens']:
            lines.append(f'- and {len(b["recurring"]) - LIMITS["opens"]} more')
    unplanned = Counter((u['net'], u['a'], u['b'], u['outcome']) for s in seeds for u in s.get('unplanned', []))
    if unplanned:
        lines.append(
            'Unplanned by the global plan [finish/plan-summary]: '
            + '; '.join(f'{n} {a}-{b} ({o}, {k} seeds)' for (n, a, b, o), k in unplanned.most_common(3))
        )
    fails = Counter(f['text'] for s in seeds for f in s.get('distance_fails', []))
    for text, k in fails.most_common(3):
        lines.append(f'Distance row fails ({k} seeds): {text} [case]')
    copper = min((s for s in seeds if s.get('support_copper')), key=lambda s: s['opens'] or 0, default=None)
    if copper:
        lines.append(f'Support copper, s{copper["seed"]} [case]:')
        lines += ['- ' + c['text'][:200] for c in copper['support_copper'][:4]]
        if len(copper['support_copper']) > 4:
            lines.append(f'- and {len(copper["support_copper"]) - 4} more (summary.json)')
    lines.append(reproducibility_text(seeds, b['couplings']))
    limits = stage_text(seeds)
    if limits:
        lines.append('Time and limits [case]:')
        lines += ['- ' + t for t in limits]
    early = early_text(b)
    if early:
        lines.append('Early warnings [design, case]:')
        lines += ['- ' + t for t in early[: LIMITS['warnings']]]
    if b['pressure']:
        lines += pressure_text(b['pressure'])
    for c in b['couplings']:
        lines.append(f'Coupling: {c}')
    return lines


def _minutes(seeds: Sequence[Mapping[str, Any]]) -> str:
    m = [s['minutes'] for s in seeds if s.get('minutes')]
    return f'{min(m):.1f}-{max(m):.1f} min' if m else 'time not recorded'


def open_text(g: Mapping[str, Any]) -> str:
    where = f'{g["pad"]} ({g["side"]})' if g['pad'] and g['side'] else (g['pad'] or 'track end')
    at = f' at ({g["at"][0]:.1f}, {g["at"][1]:.1f})' if g['at'] else ''
    text = f'{g["net"]}: {where}{at}, seeds {_seeds(g["seeds"])}; {g["why"]}'
    if g.get('wrong'):
        text += '; it leaves on the side away from the rest of its net'
    for pad, front in (g.get('also') or {}).items():
        text += f'; the other end {pad} has no copper either' + (
            ' (in front: ' + ', '.join(_front_item(r) for r in front) + ')' if front else ''
        )
    if g['front']:
        text += '; in front: ' + ', '.join(_front_item(r) for r in g['front'])
    a = g.get('attempts')
    if a:
        text += f'; router: {a["attempts"]} tries, last {a["last"]}'
    return text


def _front_item(r: Mapping[str, Any]) -> str:
    if r['what'] == 'part':
        return f'{r["name"]} ({r["kind"]}) {r["out"]} mm'
    name = r.get('name') or r.get('net')
    return f'{r["what"]} {name} {r["out"]}/{r["across"]:+}'


def stage_text(seeds: Sequence[Mapping[str, Any]]) -> list[str]:
    """One line per stage over all seeds: time range, what stopped it, the reasons of the slowest seed, and whether
    more allotment would help (and how to give it) or not (and why)."""
    by_stage = defaultdict(list)
    for s in seeds:
        for st in s['stages']:
            by_stage[st['stage']].append((s['seed'], st))
    lines = []
    for stage, rows in by_stage.items():
        times = [st['seconds'] for _, st in rows]
        stops = Counter(st['stopped'] for _, st in rows)
        seed, slow = max(rows, key=lambda r: r[1]['seconds'])
        stop = ', '.join(f'{STOP_WORDS.get(k, k)} {v}' for k, v in stops.items())
        text = f'{stage} {min(times):.0f}-{max(times):.0f} s ({stop}); s{seed}: ' + '; '.join(slow['why'][:3])
        helps = [st for _, st in rows if st.get('more_helps')]
        causes = {st['cause'] for _, st in rows if st.get('cause')}
        if helps:
            text += f'. More allotment may help: {helps[0]["knob"]}'
        elif causes:
            hit = sum(1 for _, st in rows if st.get('cause'))
            text += f'. More time would not help ({hit} of {len(rows)} seeds): ' + sorted(causes)[0]
        lines.append(text)
    return lines


def reproducibility_text(seeds: Sequence[Mapping[str, Any]], couplings: Sequence[str] = ()) -> str:
    """Whether the seeds' results should repeat: a stage that stopped on a wall-clock limit (or a global plan that
    did) depends on how fast the machine ran it, so its result may differ with the load (other workers, other
    boards in the same invocation)."""
    timed = defaultdict(list)
    for s in seeds:
        for st in s['stages']:
            if st['stopped'] == 'time' or 'time' in str(st.get('plan_termination', '')):
                timed[st['stage']].append(s['seed'])
    if couplings:
        return (
            'Reproducibility: engine options differed between seeds at their start: a seed may give another '
            'result in another invocation [case]'
        )
    if not timed:
        return (
            'Reproducibility: every stage stopped on a work budget, a plateau or completion, not on a clock; '
            'the same source, library and options should give the same result [case]'
        )
    return (
        'Reproducibility: '
        + '; '.join(f'{k} stopped on its time limit on {_seeds(v)}' for k, v in timed.items())
        + ': those results depend on machine load and may not repeat [case]'
    )


STOP_WORDS = dict(work='stopped on its work budget', time='stopped on its time limit', plateau='plateau', done='done',
                  failed='failed')  # fmt: skip


def early_text(b: Mapping[str, Any]) -> list[str]:
    """Readiness errors, then what the seeds showed before routing (with how many seeds), then readiness
    warnings."""
    lines = [f'error: {r["text"]}' for r in b['readiness'] if r['severity'] == 'error']
    counts, first = Counter(), {}
    for s in b['seeds']:
        for w in s['early']:
            key = (w['kind'], w.get('part'), w['text'] if w['kind'] != 'slot-off' else '')
            counts[key] += 1
            first.setdefault(key, w)
    n = len(b['seeds'])
    lines += [f'{first[key]["text"]} ({k} of {n} seeds)' for key, k in counts.most_common()]
    lines += [f'warning: {r["text"]}' for r in b['readiness'] if r['severity'] == 'warning']
    return lines


def pressure_text(p: Mapping[str, Any]) -> list[str]:
    lines = ['Pressure (first seed; opens of all seeds) [scene, design]:']
    g = p['grids'][0]
    lines += ['    ' + line for line in grid_text(g, 'fill', extra='opens')]
    sides = [s for s in p['sides'] if s['blocked'] or s['opens']][:6]
    if sides:
        lines.append(
            '- package sides (pads, blocked, wrong side, escape ratio, opens): '
            + '; '.join(
                f'{s["part"]} {s["side"]} {s["pads"]}/{s["blocked"]}/{s["wrong"]}/{s["escape"]}/{s["opens"]}'
                for s in sides
            )
        )
    far = [r for r in p['stretch'] if r['behind'] or r['stretch'] >= 5][:3]
    if far:
        lines.append(
            '- far local nets: '
            + '; '.join(
                f'{r["part"]} {r["mm"]} mm from {r["to"]}' + (' (behind its side)' if r['behind'] else '') for r in far
            )
        )
    return lines
