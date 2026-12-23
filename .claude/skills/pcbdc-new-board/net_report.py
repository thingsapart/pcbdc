# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Critical nets measured on a routed board: length, copper area, vias, layers and distance to named copper,
each against limits; and with --board its signal paths (Board.signal_path), end to end through their series parts.
The KiCad check measures every class and path itself and summary.md tables them; this script
measures any saved .kicad_pcb, as text, without KiCad or the engine: a board routed before its classes were
declared, limits being tried out, or nets with no class.

    python3 net_report.py RUN/BOARD/seed-1/final/BOARD.kicad_pcb --board boards/BOARD.py
    python3 net_report.py BOARD.kicad_pcb --limits critical-nets.json --json
    python3 net_report.py BOARD.kicad_pcb --nets SW XIN XOUT      # measure only, no verdict

Limits: the board module's net classes (it is built, and each Board.net_class becomes an entry), or a JSON file
of entries, one per net:

    {
        'SW': dict(kind='switch_node', max_length_mm=6, max_vias=0, max_area_mm2=8, layers=('F.Cu',),
                   away_from={'FB': 1.0}, reason='LMR51610 9.1 layout: SW short, on the top layer'),
        'USB_DP': dict(kind='diff_pair', pair='USB_DM', max_vias=2, reason='USB 2.0 FS, vias in matched pairs'),
    }

Verdicts: pass, fail (a limit exceeded) or unverified (the net has no tracks, or a filled zone whose copper this
script does not measure). Copper area is the sum of track length times width (overlaps at joints count twice), so
it errs on the large side. Exit status 1 when any limit fails.

Parts
  1. Reading the board
  2. Measuring a net
  3. Judging against limits; the command line
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import sys
from pathlib import Path

from pcbdc.audits import audit_signal_paths, read_board_text, segment_length

LAYERS = ('F.Cu', *(f'In{i}.Cu' for i in range(1, 31)), 'B.Cu')

# ---- Part 1: reading the board ----


def zone_nets(text: str) -> set[str]:
    """Nets that own a filled zone (pour or plane): their copper is not measured here."""
    return set(re.findall(r'\(zone\s+\(net(?:\s+\d+)?\s+"([^"]*)"\)', text))


def load_board(path: str):
    spec = importlib.util.spec_from_file_location('board_under_review', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


def classes(board) -> dict:
    """The limits of a built board's net classes (Board.net_class), in this script's units."""
    out = {}
    for item in board.intent.get('critical_nets', ()):
        limit = dict(kind=item['kind'], reason=item['reason'])
        if 'max_length_nm' in item:
            limit['max_length_mm'] = item['max_length_nm'] / 1e6
        limit.update({k: item[k] for k in ('max_area_mm2', 'max_vias', 'layers', 'pair') if k in item})
        if 'away_from_nm' in item:
            limit['away_from'] = {net: nm / 1e6 for net, nm in item['away_from_nm'].items()}
        out[item['net']] = limit
    return out


# ---- Part 2: measuring a net ----


def _gap(a, b) -> float:
    """Edge-to-edge distance between two track segments on the same layer (nm); negative when they overlap."""

    def point(px, py, s):
        dx, dy = s[2] - s[0], s[3] - s[1]
        t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((px - s[0]) * dx + (py - s[1]) * dy) / (dx * dx + dy * dy)))
        return math.hypot(px - s[0] - t * dx, py - s[1] - t * dy)

    centre = min(point(a[0], a[1], b), point(a[2], a[3], b), point(b[0], b[1], a), point(b[2], b[3], a))
    return centre - (a[4] + b[4]) / 2


def measure(net: str, found: dict, zones: set[str], away: dict) -> dict:
    segments = found['tracks'].get(net, [])
    nearest = {}
    for other in away:
        gaps = [_gap(s, o) for s in segments for o in found['tracks'].get(other, []) if s[5] == o[5]]
        nearest[other] = round(min(gaps) / 1e6, 3) if gaps else None
    return dict(
        length_mm=round(sum(segment_length(s) for s in segments) / 1e6, 2),
        area_mm2=round(sum(segment_length(s) * s[4] for s in segments) / 1e12, 2),
        vias=len(found['vias'].get(net, ())),
        layers=sorted({LAYERS[s[5]] if s[5] < len(LAYERS) else str(s[5]) for s in segments}),
        pads=sorted({f'{p["component"]}.{p["number"]}' for p in found['pads'] if p['net'] == net}),
        zone=net in zones,
        nearest_mm=nearest,
    )


def signal_paths(board, found: dict, zones: set[str]) -> list[dict]:
    """The rows of the KiCad check's own audit (audits.audit_signal_paths) for the paths a built board declares."""
    used = {s[5] for segments in found['tracks'].values() for s in segments}
    layers = [dict(name=LAYERS[i] if i < len(LAYERS) else str(i)) for i in range(max(used, default=0) + 1)]
    design = dict(intent_json=json.dumps(board.intent), layers=layers, components=[])
    poured = [dict(net=net, layer=0, filled_regions=1) for net in sorted(zones)]
    return audit_signal_paths(design, found['tracks'], found['vias'], found['pads'], poured)


# ---- Part 3: judging against limits; the command line ----


def judge(net: str, m: dict, limit: dict, measured: dict) -> tuple[str, list[str]]:
    if not m['length_mm'] and not m['vias']:
        return ('unverified', ['no routed tracks on this net']) if limit else ('-', [])
    notes = []
    checks = (
        ('max_length_mm', m['length_mm'], 'length {:.2f} mm > {} mm'),
        ('max_area_mm2', m['area_mm2'], 'area {:.2f} mm2 > {} mm2'),
        ('max_vias', m['vias'], 'vias {} > {}'),
    )
    for key, value, text in checks:
        if key in limit and value > limit[key]:
            notes.append(text.format(value, limit[key]))
    if 'layers' in limit and set(m['layers']) - set(limit['layers']):
        notes.append(f'layers {",".join(m["layers"])} outside {",".join(limit["layers"])}')
    for other, minimum in (limit.get('away_from') or {}).items():
        gap = m['nearest_mm'].get(other)
        if gap is not None and gap < minimum:
            notes.append(f'{gap:.2f} mm from {other} < {minimum} mm')
    partner = limit.get('pair')
    if partner in measured and measured[partner]['vias'] != m['vias']:
        notes.append(f'vias {m["vias"]} against {measured[partner]["vias"]} on {partner}')
    if notes:
        return 'fail', notes
    if m['zone']:
        return 'unverified', ['the net has a filled zone: its copper is not measured']
    return ('pass' if limit else '-'), []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('board_file', type=Path, help='a routed .kicad_pcb')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--board', help='the board module: its net classes (Board.net_class)')
    source.add_argument('--limits', help='a JSON file of limits: {net: {kind, max_length_mm, ...}}')
    source.add_argument('--nets', nargs='+', help='nets to measure without limits')
    parser.add_argument('--json', action='store_true', help='print the measurements and verdicts as JSON')
    args = parser.parse_args(argv)
    board = load_board(args.board) if args.board else None
    limits = (classes(board) if board else json.loads(Path(args.limits).read_text()) if args.limits
              else {net: {} for net in args.nets})
    text = args.board_file.read_text()
    found = read_board_text(text, LAYERS)
    zones = zone_nets(text)
    measured = {net: measure(net, found, zones, limit.get('away_from') or {}) for net, limit in limits.items()}
    rows = {}
    for net, limit in limits.items():
        verdict, notes = judge(net, measured[net], limit, measured)
        rows[net] = dict(measured[net], kind=limit.get('kind', ''), verdict=verdict, notes=notes,
                         reason=limit.get('reason', ''))
    paths = signal_paths(board, found, zones) if board and board.intent.get('signal_paths') else []
    if args.json:
        print(json.dumps(dict(board=str(args.board_file), nets=rows, signal_paths=paths), indent=1))
    else:
        print(f'{args.board_file.name}: {len(rows)} critical nets')
        print('| Net | Kind | Length mm | Area mm2 | Vias | Layers | Verdict | Notes |')
        print('|---|---|---|---|---|---|---|---|')
        for net, r in rows.items():
            print(f'| {net} | {r["kind"]} | {r["length_mm"]:.2f} | {r["area_mm2"]:.2f} | {r["vias"]} | '
                  f'{",".join(r["layers"]) or "-"} | {r["verdict"]} | {"; ".join(r["notes"])} |')
        for p in paths:
            print(f'{p["status"]} path {p["name"]}: {p.get("length_nm", 0) / 1e6:.2f} mm, {p.get("vias", 0)} vias; '
                  f'{p.get("scope", "")}')
    failed = any(r['verdict'] == 'fail' for r in rows.values()) or any(p['status'] == 'fail' for p in paths)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
