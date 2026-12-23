# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Align assembly-house footprints with board footprints to correct CPL positions and rotations.

The solver matches pad numbers at quarter-turn rotations, finds the origin offset and checks that every house
pad lands on board copper. Records are keyed by (LCSC code, footprint) in orientations.json: solved for a unique
electrical placement, confirmed for a manual decision with a note, unresolved otherwise. Full export requires
a solved or confirmed record. House footprints come from EasyEDA and are cached.

    from pcbdc.orient import align, house_pads, design_pads
    align(design_pads(design, 'U1'), house_pads(raw))

Angles are counterclockwise as seen from the top. offset_mm uses the unrotated KiCad footprint frame (x right,
y down). CPL position is KiCad position plus the offset rotated by the part's angle, converted to CPL's y-up
frame. Bottom-side records require rotation 0 or 180 and no offset. CLI usage: docs/manufacturing.md.

Parts
  1. Pads and house footprints: Pad, fetching and reading the EasyEDA footprint of an LCSC part
  2. Board footprints: the pads of a compiled design's component, and its symmetries
  3. Alignment: rotation and origin offset by pad numbers, checked on positions
  4. The orientations file: records, lookup, the CPL pose of a placement
  5. Orienting a board: every assembled part, and the command line
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

Report = dict[str, Any]
SOLVER = 'pad-alignment-1'
ROTATIONS = (0, 90, 180, 270)
SOLVED = ('solved', 'confirmed')


# ---- Part 1: pads and house footprints ----


@dataclass(frozen=True)
class Pad:
    """One copper pad in a footprint's frame, millimetres, y UP (so rotations are plain counterclockwise)."""

    number: str
    x: float
    y: float
    w: float
    h: float


EASYEDA = 'https://easyeda.com/api/products/{code}/components?version=6.4.19.5'
EASYEDA_UNIT = 0.254  # EasyEDA document units are 10 mil


def house_cache() -> Path:
    """Where fetched house footprints are kept: $PCBDC_HOUSE_CACHE, else .cache/house-footprints of the project
    (the nearest pcbdc.toml at or above the working directory), else pcbdc's own cache."""
    if os.environ.get('PCBDC_HOUSE_CACHE'):
        return Path(os.environ['PCBDC_HOUSE_CACHE']).expanduser()
    from pcbdc.project import cache_root

    here = Path.cwd().resolve()
    root = next((p for p in (here, *here.parents) if (p / 'pcbdc.toml').is_file()), None)
    return (root / '.cache' if root else cache_root()) / 'house-footprints'


def fetch_house(code: str, cache: Path | None = None, refresh: bool = False, pause: float = 1.5) -> Report | None:
    """The EasyEDA component record of an LCSC part (JSON), cached per code; None when the house has none.
    The request carries only the public part code. Retries with growing pauses when the service throttles."""
    cache = Path(cache or house_cache())
    path = cache / f'{code}.json'
    if path.is_file() and not refresh:
        return json.loads(path.read_text()) or None
    cache.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(EASYEDA.format(code=code), headers={'User-Agent': 'pcbdc'})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read())
            break
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as error:
            if attempt == 5:
                raise OSError(f'{code}: house footprint not fetched ({error}); try again later') from error
            time.sleep(pause * 2 ** (attempt + 1))
    time.sleep(pause)
    record = data.get('result') if isinstance(data, dict) else None
    record = record if isinstance(record, dict) and record.get('packageDetail') else {}
    path.write_text(json.dumps(record))
    return record or None


def house_pads(record: Mapping[str, Any]) -> tuple[str, list[Pad]]:
    """(package title, pads) of an EasyEDA component record, about the footprint origin, y up."""
    package = record['packageDetail']
    data = package['dataStr']
    ox, oy = float(data['head']['x']), float(data['head']['y'])
    pads = []
    for shape in data.get('shape', []):
        if not shape.startswith('PAD~'):
            continue
        f = shape.split('~')
        x, y, w, h, number, angle = float(f[2]), float(f[3]), float(f[4]), float(f[5]), f[8], f[11] or '0'
        if round(float(angle)) % 180 == 90:
            w, h = h, w
        pads.append(Pad(number, (x - ox) * EASYEDA_UNIT, -(y - oy) * EASYEDA_UNIT, w * EASYEDA_UNIT, h * EASYEDA_UNIT))
    return package.get('title', ''), pads


def house_digest(record: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(record['packageDetail'], sort_keys=True).encode()).hexdigest()


# ---- Part 2: board footprints ----


def design_pads(design: Mapping[str, Any], ref: str) -> list[Pad]:
    """The copper pads of a component of a compiled design (design.json), in its footprint frame, y up."""
    component = next(c for c in design['components'] if c['reference'] == ref)
    first, count = int(component['first_pad']), int(component['pad_count'])
    pads = []
    for p in design['pads'][first : first + count]:
        if p.get('kind') == 'Npth' or not p.get('number'):
            continue
        w, h = p['size']['x'] / 1e6, p['size']['y'] / 1e6
        if round(p.get('angle_udeg', 0) / 1e6) % 180 == 90:
            w, h = h, w
        pads.append(Pad(str(p['number']), p['local']['x'] / 1e6, -p['local']['y'] / 1e6, w, h))
    return pads


def turned(pad: Pad, degrees: int, dx: float = 0.0, dy: float = 0.0) -> Pad:
    """The pad turned counterclockwise by a multiple of 90 degrees about the origin, then moved."""
    c, s = round(math.cos(math.radians(degrees))), round(math.sin(math.radians(degrees)))
    w, h = (pad.h, pad.w) if degrees % 180 else (pad.w, pad.h)
    return Pad(pad.number, c * pad.x - s * pad.y + dx, s * pad.x + c * pad.y + dy, w, h)


def lands_on(pad: Pad, pads: Sequence[Pad], slack: float = 0.15) -> Pad | None:
    """The pad of `pads` whose copper holds this pad's centre (with slack), if any."""
    for q in pads:
        if abs(pad.x - q.x) <= q.w / 2 + slack and abs(pad.y - q.y) <= q.h / 2 + slack:
            return q
    return None


def symmetries(pads: Sequence[Pad]) -> list[int]:
    """The rotations (not 0) that map the pad pattern onto itself, by copper alone (numbers ignored)."""
    if not pads:
        return []
    cx, cy = centre(pads)
    moved = [Pad(p.number, p.x - cx, p.y - cy, p.w, p.h) for p in pads]
    found = []
    for degrees in ROTATIONS[1:]:
        if all(
            (q := lands_on(turned(p, degrees), moved, 0.05)) is not None and abs(q.w - turned(p, degrees).w) < 0.05
            for p in moved
        ):
            found.append(degrees)
    return found


def centre(pads: Sequence[Pad]) -> tuple[float, float]:
    return sum(p.x for p in pads) / len(pads), sum(p.y for p in pads) / len(pads)


# ---- Part 3: alignment ----


def _groups(pads: Sequence[Pad]) -> dict[str, tuple[float, float]]:
    """Pad number -> centre of its pads (a number may name several pads: shields, split thermal pads)."""
    by = defaultdict(list)
    for p in pads:
        by[p.number].append(p)
    return {n: centre(ps) for n, ps in by.items()}


def _median(values: Sequence[float]) -> float:
    v = sorted(values)
    return (v[len(v) // 2] + v[(len(v) - 1) // 2]) / 2


def _fit(board: Sequence[Pad], house: Sequence[Pad], degrees: int, by_numbers: bool = True) -> Report:
    """How well the house pads, turned by `degrees`, fit the board pads: by numbers, then by copper alone."""
    bg, hg = _groups(board), _groups(turned(p, degrees) for p in house)
    common = sorted(set(bg) & set(hg))
    if common and by_numbers:
        dx = _median([bg[n][0] - hg[n][0] for n in common])
        dy = _median([bg[n][1] - hg[n][1] for n in common])
    else:
        (bx, by), (hx, hy) = centre(board), centre([turned(p, degrees) for p in house])
        dx, dy = bx - hx, by - hy
    placed = [turned(p, degrees, dx, dy) for p in house]
    by_number = defaultdict(list)
    for p in board:
        by_number[p.number].append(p)

    def agrees(n):  # the house pad(s) of this number sit on the board's copper of the same number
        here = Pad(n, hg[n][0] + dx, hg[n][1] + dy, 0, 0)
        return math.dist(bg[n], (here.x, here.y)) <= 0.15 or lands_on(here, by_number[n], 0.1) is not None

    agree = [n for n in common if agrees(n)]
    close = [n for n in agree if math.dist(bg[n], (hg[n][0] + dx, hg[n][1] + dy)) <= 0.5]
    if close and by_numbers:  # refine on the numbers whose centres nearly coincide
        dx += sum(bg[n][0] - hg[n][0] - dx for n in close) / len(close)
        dy += sum(bg[n][1] - hg[n][1] - dy for n in close) / len(close)
        placed = [turned(p, degrees, dx, dy) for p in house]
    covered = sum(lands_on(p, board) is not None for p in placed)
    residual = max((math.dist(bg[n], (hg[n][0] + dx, hg[n][1] + dy)) for n in agree), default=float('nan'))
    return dict(
        rotation_deg=degrees, dx=dx, dy=dy, common=len(common), agree=len(agree), coverage=covered / len(placed),
        residual_mm=residual, disagree=[n for n in common if n not in agree],
    )  # fmt: skip


def align(board: Sequence[Pad], house: Sequence[Pad]) -> Report:
    """The rotation and origin offset that place the house footprint on the board footprint, with the evidence.
    Decided by pad numbers (most agreeing, at least 80 % of the shared numbers and two pads) and checked on copper
    (every house pad lands on a board pad). Ties between rotations that agree equally are one placement when the
    pattern maps onto itself; otherwise the part is unresolved."""
    if not board or not house:
        return dict(status='unresolved', reason='no pads on one side')
    fits = sorted((_fit(board, house, d) for d in ROTATIONS), key=lambda f: (-f['agree'], -f['coverage']))
    best = fits[0]
    numbers = dict(
        shared=best['common'], board_only=sorted({p.number for p in board} - {p.number for p in house}),
        house_only=sorted({p.number for p in house} - {p.number for p in board}), disagree=best['disagree'],
    )  # fmt: skip
    result = dict(
        rotation_deg=best['rotation_deg'], offset_mm=[round(best['dx'], 3), round(-best['dy'], 3)],
        residual_mm=round(best['residual_mm'], 3) if best['agree'] else None, coverage=round(best['coverage'], 3),
        numbers=numbers, alternatives=[f['rotation_deg'] for f in fits[1:] if f['coverage'] >= 0.999],
    )  # fmt: skip
    if best['agree'] < 2 or best['agree'] < 0.8 * best['common']:
        reason = 'pad numbers do not identify the orientation'
        copper = [
            f['rotation_deg']
            for f in (_fit(board, house, d, by_numbers=False) for d in ROTATIONS)
            if f['coverage'] >= 0.999
        ]
        if copper:
            reason += ' (the copper fits at ' + ', '.join(map(str, copper))
            reason += ' degrees: another numbering of the same pads; confirm by hand)'
        return dict(result, status='unresolved', reason=reason)
    if best['coverage'] < 0.999:
        return dict(
            result, status='unresolved', reason=f'only {best["coverage"]:.0%} of the house pads land on board copper'
        )
    rivals = [f for f in fits[1:] if f['agree'] == best['agree'] and f['coverage'] >= 0.999]
    if rivals:
        return dict(
            result, status='unresolved', reason='equally good at ' + ', '.join(str(f['rotation_deg']) for f in rivals)
        )
    return dict(result, status='solved')


# ---- Part 4: the orientations file ----


def key(lcsc: str, footprint: str) -> str:
    return f'{lcsc}|{footprint}'


def load(path: Path | str) -> Report:
    path = Path(path)
    if not path.is_file():
        return dict(schema_version=1, house='jlcpcb', records={})
    data = json.loads(path.read_text())
    if data.get('schema_version') != 1:
        raise ValueError(f'{path}: unsupported orientations file')
    return data


def save(path: Path | str, data: Report) -> None:
    from pcbdc.compiler import atomic_write

    # resolve: a link stays a link, its target is rewritten (several projects may share one file)
    atomic_write(Path(path).resolve(), (json.dumps(data, indent=2, sort_keys=True) + '\n').encode())


def project_orientations() -> Path:
    from pcbdc.project import Project

    return Project.open().root / 'orientations.json'


def pose(record: Mapping[str, Any] | None, x: float, y: float, angle: float, bottom: bool) -> tuple | None:
    """(x, y, angle) for the house of a placement at KiCad's (x, y up, angle), or None when no decided record
    applies (none, unresolved, or a bottom-side placement the record does not cover)."""
    if not record or record.get('status') not in SOLVED:
        return None
    rotation, (ox, oy) = record['rotation_deg'] % 360, record.get('offset_mm', [0, 0])
    if bottom:
        if rotation not in (0, 180) or abs(ox) > 1e-6 or abs(oy) > 1e-6:
            return None
        return x, y, angle % 360
    a = math.radians(angle)
    ux, uy = ox, -oy  # footprint frame y down -> y up
    return x + ux * math.cos(a) - uy * math.sin(a), y + ux * math.sin(a) + uy * math.cos(a), (angle + rotation) % 360


# ---- Part 5: orienting a board ----


def board_design(source: Path | str) -> Report:
    """design.json of a seed directory, final/ directory, routed .kicad_pcb, bundle directory or the file itself."""
    path = Path(source)
    if path.is_dir() and (path / 'design.json').is_file():
        path = path / 'design.json'
    elif path.is_dir():
        boards = sorted((path / 'final' if (path / 'final').is_dir() else path).glob('*.kicad_pcb'))
        if len(boards) != 1:
            raise ValueError(f'{source}: expected one board, found {len(boards)}')
        path = boards[0]
    if path.suffix == '.kicad_pcb':
        bundle = Path(json.loads(path.with_suffix('.request.json').read_text())['bundle'])
        if not bundle.is_dir():  # written on another machine: the run's bundles/ folder holds it by name
            bundle = next((d / 'bundles' / bundle.name for d in path.parents if (d / 'bundles' / bundle.name).is_dir()),
                          bundle)  # fmt: skip
        path = bundle / 'design.json'
    return json.loads(path.read_text())


def assembled(design: Mapping[str, Any], selections: Mapping[str, Any] | None) -> dict[tuple[str, str], list[str]]:
    """(LCSC code, footprint) -> references of the parts a house places: the selection database's part where
    the board has an assignment, else the code the source declares."""
    from pcbdc.project import assignment

    found = defaultdict(list)
    for c in design['components']:
        meta = json.loads(c['metadata_json'])
        procurement = meta.get('procurement', {})
        if meta.get('exclude_from_position_files') or procurement.get('kind') == 'hand_assembly':
            continue
        row = assignment(selections, design['name'], c['reference'], None) if selections else None
        code = selections['parts'][row['part']].get('lcsc') if row else procurement.get('lcsc')
        if code:
            found[(code, c['footprint'])].append(c['reference'])
    return dict(found)


def orient(design: Mapping[str, Any], data: Report, selections=None, refresh=False, cache=None, log=print) -> Report:
    """Measure every assembled (code, footprint) of the design that has no decided record (all with refresh);
    `data` is updated in place. Confirmed records are never replaced."""
    for (code, footprint), refs in sorted(assembled(design, selections).items()):
        k = key(code, footprint)
        old = data['records'].get(k)
        if old and (old['status'] == 'confirmed' or (old['status'] == 'solved' and not refresh)):
            continue
        record = fetch_house(code, cache, refresh)
        if record is None:
            row = dict(status='unresolved', reason='the house has no footprint of this part; confirm by hand')
        else:
            title, pads = house_pads(record)
            row = dict(
                align(design_pads(design, refs[0]), pads), house_package=title, house_sha256=house_digest(record)
            )
        row.update(lcsc=code, footprint=footprint, solver=SOLVER, measured_on=f'{design["name"]}:{refs[0]}',
                   measured_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))  # fmt: skip
        data['records'][k] = row
        log(summary_line(row))
    return data


def summary_line(row: Mapping[str, Any]) -> str:
    head = f'{row["lcsc"]:>10}  {row["footprint"][:48]:48}  {row["status"]:10}'
    if row['status'] in SOLVED:
        ox, oy = row.get('offset_mm', [0, 0])
        return head + f'  rotate {row["rotation_deg"]:>3}  offset {ox:+.2f} {oy:+.2f} mm'
    return head + '  ' + row.get('reason', '')


def main(argv: Sequence[str] | None = None) -> int:
    """`pcbdc parts orient`: measure or confirm the house orientation of the assembled parts of boards."""
    p = argparse.ArgumentParser(prog='pcbdc parts orient', description=__doc__.split('\n\n')[0])
    p.add_argument('boards', nargs='*', help='seed directory, routed .kicad_pcb, bundle directory or design.json')
    p.add_argument('--orientations', type=Path, help="the orientations file (default: the project's)")
    p.add_argument('--selections', type=Path, help="the selection database (default: the project's, if any)")
    p.add_argument('--refresh', action='store_true', help='fetch the house footprints again and re-measure')
    p.add_argument('--confirm', action='append', default=[], metavar='CODE|FOOTPRINT=DEG[,DX,DY]')
    p.add_argument('--note', help='why the confirmation is right (required with --confirm)')
    a = p.parse_args(argv)
    path = a.orientations or project_orientations()
    data = load(path)
    if a.confirm and not a.note:
        p.error('--confirm needs --note')
    for item in a.confirm:
        k, value = item.rsplit('=', 1)
        numbers = [float(v) for v in value.split(',')]
        code, footprint = k.split('|', 1)
        data['records'][k] = dict(
            lcsc=code, footprint=footprint, status='confirmed', rotation_deg=int(numbers[0]) % 360,
            offset_mm=numbers[1:3] if len(numbers) == 3 else [0.0, 0.0], note=a.note,
            measured_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
            previous=data['records'].get(k),
        )  # fmt: skip
        print(summary_line(data['records'][k]))
    selections = None
    if a.boards:
        from pcbdc.project import Project

        spath = a.selections or Project.open().selections
        selections = json.loads(spath.read_text()) if spath.is_file() else None
    for board in a.boards:
        orient(board_design(board), data, selections, a.refresh)
    save(path, data)
    open_rows = [r for r in data['records'].values() if r['status'] not in SOLVED]
    print(f'{path}: {len(data["records"])} records, {len(open_rows)} unresolved', file=sys.stderr)
    return 1 if open_rows else 0
