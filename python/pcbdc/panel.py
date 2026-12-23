# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Compose checked boards into a manufacturing panel with channels or V-cuts, frames and tabs.

Definitions live in the project's panels/<name>.py:

    def build(p):
        core = p.board('core', 'runs/r1/core/seed-3')
        enc = p.board('encoder', 'runs/r1/encoder/seed-5', prefix='E_')
        p.column(core, enc, align='right')

Boards are copied with prefixes on references and nets; routing is preserved. Quarter-turn rotations use
KiCad's counterclockwise convention as seen from the top. KiCad generates the panel outline and checks DRC;
panels with disconnected material are refused. See docs/manufacturing.md for configuration and export.

Parts
  1. Definition: Panel, Channel, VCut, Frame, Tabs, MouseBites
  2. Boards: a checked seed, its outline and the keep-outs of its parts
  3. Arrangement: place, row, column, grid
  4. Free sides and tabs: classifying edges, planning tabs, mouse bites
  5. Composition: copying boards as text, the outline, the panel file and its DRC
  6. Exporting a panel: Gerber, BOM and CPL of all boards (pcbdc export PANEL_DIR)
  7. Command line: pcbdc panel
"""

from __future__ import annotations

import argparse
import csv
import io
import hashlib
import importlib.util
import json
import math
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

Report = dict[str, Any]
Point = tuple[float, float]


# ---- Part 1: definition ----


@dataclass(frozen=True)
class Channel:
    """A milled channel of this width (the tool's diameter) round every free side."""

    width: float = 2.0


@dataclass(frozen=True)
class VCut:
    """Boards abut; V-score lines between them (on `layer`), no channel and no tabs."""

    layer: str = 'User.1'


@dataclass(frozen=True)
class Frame:
    """Rails of this width round the boards' bounding box, beyond a channel."""

    rail: float = 5.0


@dataclass(frozen=True)
class MouseBites:
    """Non-plated holes in a row across each end of a tab, along the board edge (JLCPCB's guide: 0.6 mm holes, 0.35-0.4
    mm edge to edge, at least 0.3; 5-8 per 5 mm tab). Every hole lies inside the tab, side_margin from its sides, the
    row spread evenly over the rest; edge: from the board edge to the hole's edge, into the channel."""

    diameter: float = 0.6
    gap: float = 0.35  # edge to edge, as close as the tab allows: as many holes as fit at this gap, then spread
    min_gap: float = 0.3
    side_margin: float = 0.25
    edge: float = 0.05


@dataclass(frozen=True)
class Tabs:
    """Tabs on every free side: per_side (short, long) tabs, a side counting as long from long_side mm. Best effort:
    each tab is as wide as fits near its place, from width (JLCPCB's minimum for breakaway with mouse bites, 5 mm)
    down to min_width in steps of 0.5 mm."""

    width: float = 5.0
    min_width: float = 2.0
    per_side: tuple[int, int] = (2, 3)
    long_side: float = 40.0
    end_inset: float = 3.0  # tabs near the ends sit this far in from the end of the straight run
    min_spacing: float = 3.0  # between two tabs of one side, edge to edge
    part_clearance: float = 1.0  # no placed part this close to the edge along a tab (plus margin)
    copper_clearance: float = 0.5  # no pad this close to the edge along a tab
    margin: float = 0.25  # added on both sides of the tab along the edge
    min_run: float = 5.0  # shorter straight runs get no tab
    mousebites: Optional[MouseBites] = MouseBites()


@dataclass
class PanelBoard:
    name: str
    source: Path  # the routed .kicad_pcb
    prefix: str
    rotation: int = 0  # KiCad's sense, about the board's origin, before the offset
    copy: Optional[Path] = None  # the turned copy the panel is made from (rotation != 0)
    dx: float = 0.0
    dy: float = 0.0
    outline: list[Point] = field(default_factory=list)  # own coordinates, mm
    cutouts: list[list[Point]] = field(default_factory=list)
    parts: list[Report] = field(default_factory=list)  # {ref, placed, courtyard box, pads [boxes]}
    design: Report = field(default_factory=dict)

    def moved(self, pts: Sequence[Point]) -> list[Point]:
        return [(x + self.dx, y + self.dy) for x, y in pts]

    @property
    def box(self) -> tuple[float, float, float, float]:
        xs, ys = [p[0] for p in self.outline], [p[1] for p in self.outline]
        return min(xs) + self.dx, min(ys) + self.dy, max(xs) + self.dx, max(ys) + self.dy


class Panel:
    """What a panel definition builds: boards, their arrangement, separation, frame, fill and tabs."""

    def __init__(self, name: str, root: Path):
        self.name, self.root = name, Path(root)
        self.boards: list[PanelBoard] = []
        self.separation: Channel | VCut = Channel()
        self.frame: Optional[Frame] = None
        self.fill = False
        self.tabs: Optional[Tabs] = Tabs()

    def board(
        self, name: str, source: Optional[str | Path] = None, prefix: Optional[str] = None, rotation: int = 0
    ) -> PanelBoard:
        """Add a checked board: a seed directory (its final/ or the given round's), a final/ directory or the
        .kicad_pcb itself, relative to the project. Without a source, `name` is looked up in the project's
        panels/boards.json: {name: {"board": board name, "source": path}}, so that a definition can ask for 'core'
        and a project's script decide which routed revision that is. prefix: for its references and nets (default:
        none for the first board, B<n>_ for the others). rotation: 0, 90, 180 or 270 degrees, KiCad's sense."""
        if source is None:
            table = self.root / 'panels' / 'boards.json'
            entry = json.loads(table.read_text()).get(name) if table.is_file() else None
            if not entry:
                raise ValueError(f'{name}: no source given and no entry in {table}')
            name, source = entry['board'], entry['source']
        path = locate_board(self.root / source)
        prefix = prefix if prefix is not None else ('' if not self.boards else f'B{len(self.boards) + 1}_')
        if any(b.prefix == prefix for b in self.boards):
            raise ValueError(f'{name}: prefix {prefix!r} is taken')
        if rotation % 90 or rotation % 360 not in (0, 90, 180, 270):
            raise ValueError(f'{name}: rotation {rotation} is not a quarter turn')
        b = PanelBoard(name, path, prefix, rotation % 360)
        load_board(b)
        self.boards.append(b)
        return b

    @property
    def gap(self) -> float:
        return self.separation.width if isinstance(self.separation, Channel) else 0.0

    def place(self, board: PanelBoard, at: Point) -> None:
        place(board, at)

    def row(self, *boards: PanelBoard, align: str = 'top') -> None:
        line(list(boards), 'row', align, self.gap)

    def column(self, *boards: PanelBoard, align: str = 'left') -> None:
        line(list(boards), 'column', align, self.gap)

    def grid(self, *boards: PanelBoard, columns: int = 2) -> None:
        grid(list(boards), columns, self.gap)


# ---- Part 2: boards ----


def locate_board(path: Path) -> Path:
    if path.suffix == '.kicad_pcb':
        return path
    folder = path / 'final' if (path / 'final').is_dir() else path
    boards = sorted(folder.glob('*.kicad_pcb'))
    if len(boards) != 1:
        raise ValueError(f'{path}: expected one routed board, found {len(boards)}')
    return boards[0]


def board_design(board: Path) -> Report:
    request = json.loads(board.with_suffix('.request.json').read_text())
    bundle = Path(request['bundle'])
    if not bundle.is_dir():  # written on another machine: the run's bundles/ folder holds it by name
        bundle = next(
            (d / 'bundles' / bundle.name for d in board.parents if (d / 'bundles' / bundle.name).is_dir()), bundle
        )
    return json.loads((bundle / 'design.json').read_text())


def turn(p: Point, degrees: int) -> Point:
    """A point turned about the origin by KiCad's rotation (counterclockwise as seen, y down)."""
    a = math.radians(degrees)
    c, s = round(math.cos(a)), round(math.sin(a))
    return p[0] * c + p[1] * s, -p[0] * s + p[1] * c


def load_board(b: PanelBoard) -> None:
    """Outline and cutouts from the compiled design (turned with the board); parts (courtyards, pads, placed or
    not) from the board file, or from its turned copy once there is one (build)."""
    b.design = board_design(b.source)
    mm = lambda vs: [turn((v['x'] / 1e6, v['y'] / 1e6), b.rotation) for v in vs]
    b.outline = mm(b.design['outline']['vertices'])
    b.cutouts = [mm(c['vertices']) for c in b.design.get('cutouts', [])]
    b.parts = footprint_boxes((b.copy or b.source).read_text())


def _items(text: str, key: str):
    """Every '(key ...)' expression in text, balanced."""
    for m in re.finditer(r'\(' + key + r'[\s)]', text):
        depth, i, in_str = 0, m.start(), False
        while True:
            c = text[i]
            if in_str:
                in_str = c != '"' or text[i - 1] == '\\'
            elif c == '"':
                in_str = True
            elif c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth == 0:
                    yield text[m.start() : i + 1]
                    break
            i += 1


def footprint_boxes(text: str) -> list[Report]:
    """{ref, placed, courtyard (x0, y0, x1, y1) or None, pads [boxes]} of every footprint, board coordinates."""
    out = []
    for fp in _items(text, 'footprint'):
        ref = re.search(r'\(property "Reference" "([^"]*)"', fp)
        at = re.search(r'\n\s*\(at ([-\d.]+) ([-\d.]+)(?: ([-\d.]+))?\)', fp)
        x, y, a = float(at.group(1)), float(at.group(2)), float(at.group(3) or 0)
        c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
        to_board = lambda px, py: (x + px * c + py * s, y - px * s + py * c)
        side = 'B' if re.search(r'\(layer "B\.Cu"\)', fp[:300]) else 'F'
        court = []
        for kind in ('fp_line', 'fp_rect', 'fp_poly', 'fp_circle', 'fp_arc'):
            for g in _items(fp, kind):
                if f'"{side}.CrtYd"' in g:
                    court += [
                        to_board(float(u), float(v))
                        for u, v in re.findall(r'\((?:start|end|mid|xy|center) ([-\d.]+) ([-\d.]+)\)', g)
                    ]
        pads = []
        for p in _items(fp, 'pad'):
            pa = re.search(r'\(at ([-\d.]+) ([-\d.]+)(?: ([-\d.]+))?\)', p)
            size = re.search(r'\(size ([-\d.]+) ([-\d.]+)\)', p)
            if not pa or not size:
                continue
            cx, cy = to_board(float(pa.group(1)), float(pa.group(2)))
            w, h = float(size.group(1)), float(size.group(2))
            if round((float(pa.group(3) or 0)) / 90) % 2:  # pad angle in the file is absolute
                w, h = h, w
            r = max(w, h) / 2 if round(float(pa.group(3) or 0)) % 90 else 0
            pads.append((cx - (r or w / 2), cy - (r or h / 2), cx + (r or w / 2), cy + (r or h / 2)))
        box = None
        if court:
            box = (
                min(p[0] for p in court),
                min(p[1] for p in court),
                max(p[0] for p in court),
                max(p[1] for p in court),
            )
        out.append(
            dict(ref=ref.group(1) if ref else '', placed='exclude_from_pos_files' not in fp, courtyard=box, pads=pads)
        )
    return out


# ---- Part 3: arrangement ----


def place(board: PanelBoard, at: Point) -> None:
    """Move the board so that its bounding box's top-left corner is at `at` (panel = first board's frame)."""
    x0, y0, _, _ = board.box
    board.dx += at[0] - x0
    board.dy += at[1] - y0


def line(boards: list[PanelBoard], direction: str, align: str, gap: float) -> None:
    """Boards one after another (row: left to right, column: top to bottom), `gap` apart, aligned on the first
    board: top/middle/bottom for a row, left/centre/right for a column."""
    first = boards[0].box
    cursor = first[2] + gap if direction == 'row' else first[3] + gap
    for b in boards[1:]:
        x0, y0, x1, y1 = b.box
        w, h = x1 - x0, y1 - y0
        if direction == 'row':
            y = {'top': first[1], 'middle': (first[1] + first[3] - h) / 2, 'bottom': first[3] - h}[align]
            place(b, (cursor, y))
            cursor += w + gap
        else:
            x = {'left': first[0], 'centre': (first[0] + first[2] - w) / 2, 'center': (first[0] + first[2] - w) / 2,
                 'right': first[2] - w}[align]  # fmt: skip
            place(b, (x, cursor))
            cursor += h + gap


def grid(boards: list[PanelBoard], columns: int, gap: float) -> None:
    """Rows of `columns` boards, each cell as large as the largest board, top-left aligned."""
    w = max(b.box[2] - b.box[0] for b in boards)
    h = max(b.box[3] - b.box[1] for b in boards)
    x0, y0 = boards[0].box[:2]
    for i, b in enumerate(boards):
        place(b, (x0 + (i % columns) * (w + gap), y0 + (i // columns) * (h + gap)))


# ---- Part 4: free sides and tabs ----


def inside(p: Point, poly: Sequence[Point]) -> bool:
    x, y, hit = p[0], p[1], False
    for (x1, y1), (x2, y2) in zip(poly, list(poly[1:]) + [poly[0]]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def edges(poly: Sequence[Point], minimum: float) -> list[tuple[Point, Point, Point]]:
    """(start, end, outward unit normal) of the straight edges at least `minimum` long."""
    out = []
    for a, b in zip(poly, list(poly[1:]) + [poly[0]]):
        length = math.dist(a, b)
        if length < minimum:
            continue
        n = ((b[1] - a[1]) / length, -(b[0] - a[0]) / length)
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        if inside((mid[0] + n[0] * 0.01, mid[1] + n[1] * 0.01), poly):
            n = (-n[0], -n[1])
        out.append((a, b, n))
    return out


def free_sides(panel: Panel) -> list[Report]:
    """Runs of straight board edge and what each faces across the separation: another board (by index), 'waste'
    (fill or frame) or nothing (an outer edge). Board-to-board runs are listed once, from the lower index."""
    gap = panel.gap
    outlines = [b.moved(b.outline) for b in panel.boards]
    box = panel_box(panel)
    runs = []
    for i, poly in enumerate(outlines):
        for a, b, n in edges(poly, panel.tabs.min_run if panel.tabs else 3.0):
            length = math.dist(a, b)
            d = ((b[0] - a[0]) / length, (b[1] - a[1]) / length)
            steps = max(2, int(length / 0.5))
            current, start = None, None
            for k in range(steps + 1):
                t = 0.25 + (length - 0.5) * k / steps
                p = (a[0] + d[0] * t, a[1] + d[1] * t)
                facing = facing_at(p, n, i, outlines, gap, box, panel)
                if facing != current:
                    if current is not None:
                        runs.append(dict(board=i, a=a, d=d, n=n, t0=start, t1=t, facing=current))
                    current, start = facing, t
            runs.append(dict(board=i, a=a, d=d, n=n, t0=start, t1=length - 0.25, facing=current))
    return [
        r for r in runs if r['facing'] is not None and not (isinstance(r['facing'], int) and r['facing'] < r['board'])
    ]


def facing_at(p, n, own, outlines, gap, box, panel):
    probe = (p[0] + n[0] * (gap + 0.2), p[1] + n[1] * (gap + 0.2))
    near = (p[0] + n[0] * max(gap - 0.2, 0.05), p[1] + n[1] * max(gap - 0.2, 0.05))
    for j, poly in enumerate(outlines):
        if j != own and inside(probe, poly):
            return j if not inside(near, poly) else None  # closer than the separation: not a proper seam
    if any(inside(near, poly) for j, poly in enumerate(outlines) if j != own):
        return None
    if panel.frame is not None or panel.fill:
        x0, y0, x1, y1 = box
        beyond = (p[0] + n[0] * (2 * gap + 0.2), p[1] + n[1] * (2 * gap + 0.2))
        if any(inside(beyond, poly) for j, poly in enumerate(outlines) if j != own):
            return None  # another board within two channels: the channels merge, no waste between them
        deep = (p[0] + n[0] * (gap + MIN_WASTE), p[1] + n[1] * (gap + MIN_WASTE))
        if x0 < deep[0] < x1 and y0 < deep[1] < y1 and not any(inside(deep, poly) for poly in outlines):
            return 'waste'  # waste at least MIN_WASTE deep beyond the channel: a piece worth a tab
    return None


MIN_WASTE = 3.0  # thinner waste is milled away with the channel (kicad_worker drops untabbed waste pieces)


def panel_box(panel: Panel) -> tuple[float, float, float, float]:
    """The boards' bounding box; with a frame, grown by the channel and the rails."""
    boxes = [b.box for b in panel.boards]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    if panel.frame is not None:
        g = panel.gap + panel.frame.rail
        return x0 - g, y0 - g, x1 + g, y1 + g
    return x0, y0, x1, y1


def blocked_intervals(run: Report, boards: Sequence[PanelBoard], tabs: Tabs, gap: float) -> list[tuple[float, float]]:
    """Intervals of the run's parameter t where a tab may not stand: a placed part within part_clearance of the
    edge, or any pad within copper_clearance, on the run's board or on the board it faces."""
    a, d, n = run['a'], run['d'], run['n']
    out = []
    sides = [(run['board'], 0.0, 1.0)]
    if isinstance(run['facing'], int):
        sides.append((run['facing'], gap, -1.0))  # the facing board's edge, seen from its inside
    for index, shift, sign in sides:
        b = boards[index]
        for part in b.parts:
            boxes = [(part['courtyard'], tabs.part_clearance)] if part['courtyard'] else []
            boxes += [(pad, tabs.copper_clearance) for pad in part['pads']]
            for box, clearance in boxes:
                corners = [(box[0] + b.dx, box[1] + b.dy), (box[2] + b.dx, box[1] + b.dy),
                           (box[0] + b.dx, box[3] + b.dy), (box[2] + b.dx, box[3] + b.dy)]  # fmt: skip
                ts = [(c[0] - a[0]) * d[0] + (c[1] - a[1]) * d[1] for c in corners]
                ns = [((c[0] - a[0]) * n[0] + (c[1] - a[1]) * n[1] - shift) * sign for c in corners]
                # ns: distance outwards from the edge (negative: inside the board)
                if max(ns) < -clearance:
                    continue  # further inside than the clearance
                if box is part['courtyard'] and not part['placed'] and max(ns) <= 0:
                    continue  # fitted by hand after depaneling, inside the board: no stress on it; one that overhangs
                    # the edge (a connector face flush with a wall) keeps the tab and its nub away
                if min(ns) > gap + 0.01 and shift == 0:
                    continue  # beyond the channel entirely
                out.append((min(ts) - tabs.margin, max(ts) + tabs.margin))
    return out


def plan_tabs(panel: Panel) -> tuple[list[Report], list[Report]]:
    """(tabs, sides): tab centres on every free side, and per side the tabs asked and placed."""
    tabs, sides = [], []
    if panel.tabs is None or not isinstance(panel.separation, Channel):
        return tabs, sides
    t = panel.tabs
    widths = [round(t.width - 0.5 * k, 3) for k in range(int((t.width - t.min_width) / 0.5) + 1)]
    for run in free_sides(panel):
        # The ends of a run: the facing edge is rounded there (a board's corner, or the channel's round end next to
        # the waste), so a tab keeps clear of them and its holes stay in straight copper-free board.
        end = (max(panel.gap, 1.0) if run['facing'] == 'waste' else 1.0) + t.margin
        t0, t1 = run['t0'] + end, run['t1'] - end
        length = run['t1'] - run['t0']
        if length < t.min_run:
            continue  # a sliver where an edge changes what it faces
        if t1 - t0 < t.min_width:
            sides.append(dict(run_report(run, panel), asked=0, placed=0, widths=[]))
            continue
        count = t.per_side[0] if length < t.long_side else t.per_side[1]
        inset = min(t.end_inset + t.width / 2, (t1 - t0) / 4)
        targets = {1: [(t0 + t1) / 2], 2: [t0 + inset, t1 - inset]}.get(count, [t0 + inset, (t0 + t1) / 2, t1 - inset])
        reach = (t1 - t0) / (2 * len(targets))  # a tab stays in its share of the side
        blocked = blocked_intervals(run, panel.boards, t, panel.gap)
        chosen = []
        for target in targets:
            for w in widths:  # the widest tab that stands within its share
                spot = nearest_free(target, t0 + w / 2, t1 - w / 2, w, blocked, chosen, t.min_spacing, reach)
                if spot is not None:
                    chosen.append((spot, w))
                    break
        a, d, n = run['a'], run['d'], run['n']
        for c, w in chosen:
            tabs.append(dict(board=run['board'], facing=run['facing'], centre=(a[0] + d[0] * c, a[1] + d[1] * c), d=d, n=n,
                             width=w))  # fmt: skip
        sides.append(
            dict(run_report(run, panel), asked=len(targets), placed=len(chosen), widths=[w for _, w in chosen])
        )
    return tabs, sides


def run_report(run: Report, panel: Panel) -> Report:
    facing = run['facing']
    return dict(
        board=panel.boards[run['board']].name, facing=panel.boards[facing].name if isinstance(facing, int) else facing,
        start=[round(run['a'][0] + run['d'][0] * run['t0'], 3), round(run['a'][1] + run['d'][1] * run['t0'], 3)],
        length=round(run['t1'] - run['t0'], 2),
    )  # fmt: skip


def nearest_free(target, lo, hi, width, blocked, chosen, spacing, reach=None, step=0.1):
    """The free place nearest `target` for a tab of `width` within [lo, hi] and `reach` of the target: clear of the
    blocked intervals and `spacing` (edge to edge) from the chosen (centre, width) tabs; None if there is none."""
    reach = (hi - lo) if reach is None else reach
    for k in range(int(reach / step) + 1):
        for t in (target + k * step, target - k * step):
            if not lo <= t <= hi:
                continue
            if any(t + width / 2 > s and t - width / 2 < e for s, e in blocked):
                continue
            if any(abs(t - c) < (width + w) / 2 + spacing for c, w in chosen):
                continue
            return t
    return None


def tab_polygon(tab: Report, gap: float) -> list[Point]:
    (cx, cy), d, n = tab['centre'], tab['d'], tab['n']
    h = tab['width'] / 2
    out = []
    for u, v in ((-h, -0.02), (h, -0.02), (h, gap + 0.02), (-h, gap + 0.02)):
        out.append((cx + d[0] * u + n[0] * v, cy + d[1] * u + n[1] * v))
    return out


def bite_holes(tab: Report, gap: float, bites: MouseBites) -> list[Point]:
    """Hole centres of the two rows of a tab, one along each channel edge: as many holes as fit inside the tab
    (side_margin from its sides) at the preferred gap, spread evenly; one row only where the channel is too narrow
    for two."""
    (cx, cy), d, n = tab['centre'], tab['d'], tab['n']
    r = bites.diameter / 2
    span = tab['width'] - 2 * bites.side_margin  # where hole material may be
    count = max(1, int((span + bites.gap) / (bites.diameter + bites.gap)))
    if count > 1 and (span - count * bites.diameter) / (count - 1) < bites.min_gap:
        count -= 1
    us = [0.0] if count == 1 else [-(span / 2 - r) + (span - 2 * r) * k / (count - 1) for k in range(count)]
    near, far = bites.edge + r, gap - bites.edge - r
    rows = [near, far] if far - near >= bites.diameter + bites.min_gap else [gap / 2]
    return [(cx + d[0] * u + n[0] * v, cy + d[1] * u + n[1] * v) for v in rows for u in us]


# Support: how well each board is held. The KiCad worker splits the panel into its pieces without the tabs (every
# board, every waste piece, the frame); each tab joins the two pieces at its ends. A waste piece joined to one piece
# only holds nothing and is left out. Per board: tabs, their total width, the sides they are on, how far they are
# spread, and the lever: how far the board reaches beyond the hull of its tabs (one tab: a point; tabs on one side: a
# segment), against the support's spread. A tab whose loss would cut a board off the largest piece is critical.

SUPPORT = dict(lever_ratio=1.5, min_tabs=2, min_share=0.03)  # warning thresholds


def interior_point(poly: Sequence[Point]) -> Point:
    """A point well inside a polygon: its centroid if inside, else the inside grid point farthest from the edges."""
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    c = (sum(xs) / len(xs), sum(ys) / len(ys))
    if inside(c, poly):
        return c
    best, score = c, -1.0
    for i in range(1, 20):
        for j in range(1, 20):
            p = (min(xs) + (max(xs) - min(xs)) * i / 20, min(ys) + (max(ys) - min(ys)) * j / 20)
            if inside(p, poly):
                s = min(_segment_distance(p, a, b) for a, b in zip(poly, list(poly[1:]) + [poly[0]]))
                if s > score:
                    best, score = p, s
    return best


def _segment_distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    k = 0.0 if length == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length))
    return math.dist(p, (a[0] + k * dx, a[1] + k * dy))


def _hull(points: Sequence[Point]) -> list[Point]:
    pts = sorted(set((round(x, 6), round(y, 6)) for x, y in points))
    if len(pts) <= 2:
        return pts
    cross = lambda o, a, b: (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 1e-9:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 1e-9:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _distance_to_hull(p: Point, hull: Sequence[Point]) -> float:
    if len(hull) == 1:
        return math.dist(p, hull[0])
    if len(hull) >= 3 and inside(p, hull):
        return 0.0
    return min(_segment_distance(p, a, b) for a, b in zip(hull, list(hull[1:]) + [hull[0]]))


def tab_probes(panel: Panel, tabs: Sequence[Report]) -> list[Point]:
    """Points the worker locates: both ends of every tab (inside the two pieces it joins), then one point inside
    every board."""
    out = []
    for tab in tabs:
        (cx, cy), n = tab['centre'], tab['n']
        out += [(cx - n[0] * 0.3, cy - n[1] * 0.3), (cx + n[0] * (panel.gap + 0.3), cy + n[1] * (panel.gap + 0.3))]
    return out + [interior_point(b.moved(b.outline)) for b in panel.boards]


def support(panel: Panel, tabs: Sequence[Report], outline: Report) -> Report:
    """Per board: tabs, width, sides, spread, lever, critical tabs and warnings (module notes above)."""
    where, pieces = outline['probes'], outline['apart']
    board_piece = where[2 * len(tabs) :]
    names = {piece: b.name for piece, b in zip(board_piece, panel.boards)}
    links = []
    for k, tab in enumerate(tabs):
        a, b = where[2 * k], where[2 * k + 1]
        if a >= 0 and b >= 0 and a != b:
            links.append((a, b, tab))
    # waste pieces joined to one other piece only hold nothing
    live = set(range(len(pieces)))
    while True:
        dead = {
            p
            for p in live
            if p not in names
            and len({q for a, b, _ in links for q in (a, b) if p in (a, b) and q != p and q in live}) <= 1
        }
        if not dead:
            break
        live -= dead
    links = [(a, b, tab) for a, b, tab in links if a in live and b in live]
    root = max(live, key=lambda p: pieces[p]['area_mm2'])

    def reaches(skip=None) -> set:
        seen, todo = {root}, [root]
        while todo:
            p = todo.pop()
            for k, (a, b, _) in enumerate(links):
                if k != skip and p in (a, b):
                    q = b if p == a else a
                    if q not in seen:
                        seen.add(q)
                        todo.append(q)
        return seen

    held = reaches()
    report = {}
    for piece, b in zip(board_piece, panel.boards):
        own = [(tab, 1.0 if a == piece else -1.0) for a, c, tab in links if piece in (a, c)]
        centres = [tab['centre'] for tab, _ in own]
        width = sum(tab['width'] for tab, _ in own)
        sides = sorted({(round(tab['n'][0] * s, 2), round(tab['n'][1] * s, 2)) for tab, s in own})
        outline_pts = b.moved(b.outline)
        perimeter = sum(math.dist(p, q) for p, q in zip(outline_pts, outline_pts[1:] + outline_pts[:1]))
        spread = max((math.dist(p, q) for p in centres for q in centres), default=0.0)
        hull = _hull(centres) if centres else []
        lever = max((_distance_to_hull(p, hull) for p in outline_pts), default=0.0) if hull else float('inf')
        base = max(spread, width, 1e-9)
        critical = [k for k in range(len(links)) if piece in held and piece not in reaches(skip=k)]
        warn = []
        if piece not in held:
            warn.append('not held: no chain of tabs to the rest of the panel')
        if len(own) < SUPPORT['min_tabs']:
            warn.append(f'{len(own)} tab{"s" * (len(own) != 1)} only')
        if len(sides) == 1 and lever / base > SUPPORT['lever_ratio']:
            warn.append(f'tabs on one side only: the far edge is {lever:.0f} mm out over a {base:.0f} mm support '
                        f'(lever {lever / base:.1f})')  # fmt: skip
        elif len(sides) > 1 and lever / base > 2 * SUPPORT['lever_ratio']:
            warn.append(f'tabs bunched: the far edge is {lever:.0f} mm out over a {base:.0f} mm support')
        if critical:
            warn.append(f'hangs on {len(critical)} critical tab{"s" * (len(critical) > 1)} (losing one cuts it off)')
        if own and width < 2 * panel.tabs.width:
            warn.append(f'{width:.1f} mm of tab in all, less than two full {panel.tabs.width:g} mm tabs')
        if width / perimeter < SUPPORT['min_share']:
            warn.append(f'{width:.1f} mm of tab on a {perimeter:.0f} mm edge ({width / perimeter:.1%})')
        report[b.name] = dict(
            tabs=len(own), tab_width_mm=round(width, 2), sides=len(sides), spread_mm=round(spread, 1),
            lever_mm=round(lever, 1) if lever != float('inf') else None,
            lever_ratio=round(lever / base, 2) if lever != float('inf') else None,
            edge_share=round(width / perimeter, 4), critical_tabs=len(critical), warnings=warn,
        )  # fmt: skip
    waste = [dict(bbox=[round(v, 2) for v in pieces[p]['bbox']], area_mm2=round(pieces[p]['area_mm2'], 1),
                  holds=p in live) for p in range(len(pieces)) if p not in names]  # fmt: skip
    return dict(boards=report, waste=waste, thresholds=SUPPORT)


def idle_tabs(panel: Panel, tabs: Sequence[Report], outline: Report) -> set:
    """Indices of the tabs that only tie waste pieces holding nothing (joined to one other piece) to the panel."""
    where, boards = outline['probes'], set(outline['probes'][2 * len(tabs) :])
    pieces = {p for k in range(len(tabs)) for p in where[2 * k : 2 * k + 2] if p >= 0}
    neighbours = {p: {q for k in range(len(tabs)) for q in where[2 * k : 2 * k + 2] if p in where[2 * k : 2 * k + 2] and q != p}
                  for p in pieces}  # fmt: skip
    idle = {p for p in pieces if p not in boards and len(neighbours[p]) <= 1}
    return {k for k in range(len(tabs)) if set(where[2 * k : 2 * k + 2]) & idle}


def vcut_lines(panel: Panel) -> list[tuple[Point, Point]]:
    """Straight score lines along every board-to-board seam, across the whole panel."""
    x0, y0, x1, y1 = panel_box(panel)
    lines = set()
    for b in panel.boards:
        bx0, by0, bx1, by1 = b.box
        for o in panel.boards:
            if o is b:
                continue
            ox0, oy0, ox1, oy1 = o.box
            if abs(bx1 - ox0) < 1e-3:
                lines.add(((round(bx1, 4), y0), (round(bx1, 4), y1)))
            if abs(by1 - oy0) < 1e-3:
                lines.add(((x0, round(by1, 4)), (x1, round(by1, 4))))
    return sorted(lines)


# ---- Part 5: composition ----


COPIED = (
    'footprint',
    'segment',
    'arc',
    'via',
    'zone',
    'gr_line',
    'gr_rect',
    'gr_poly',
    'gr_arc',
    'gr_circle',
    'gr_text',
    'gr_curve',
)


def top_level(text: str) -> list[str]:
    """The top-level children of '(kicad_pcb ...)'."""
    start = text.index('(kicad_pcb')
    i, depth, children, item_start, in_str = start + 1, 1, [], None, False
    while i < len(text):
        c = text[i]
        if in_str:
            if c == '\\':
                i += 2
                continue
            in_str = c != '"'
        elif c == '"':
            in_str = True
        elif c == '(':
            depth += 1
            if depth == 2:
                item_start = i
        elif c == ')':
            depth -= 1
            if depth == 1 and item_start is not None:
                children.append(text[item_start : i + 1])
                item_start = None
            elif depth == 0:
                return children
        i += 1
    raise ValueError('Unbalanced board file')


def kind(item: str) -> str:
    return re.match(r'\((\w+)', item).group(1)


def is_edge(item: str) -> bool:
    return kind(item).startswith('gr_') and re.search(r'\(layer "Edge\.Cuts"\)', item) is not None


def _shift(item: str, dx: float, dy: float, keys: Sequence[str]) -> str:
    move = lambda m: f'({m.group(1)} {float(m.group(2)) + dx:.6f} {float(m.group(3)) + dy:.6f}'
    return re.sub(r'\((%s) (-?[\d.]+) (-?[\d.]+)' % '|'.join(keys), move, item)


def _shift_footprint(item: str, dx: float, dy: float) -> str:
    """Only the footprint's own (at x y [r]) is in board coordinates; its children are relative to it."""
    depth, i, in_str = 0, 0, False
    while i < len(item):
        c = item[i]
        if in_str:
            in_str = c != '"'
        elif c == '"':
            in_str = True
        elif c == '(':
            depth += 1
            if depth == 2 and item.startswith('(at ', i):
                end = item.index(')', i)
                return item[:i] + _shift(item[i : end + 1], dx, dy, ('at',)) + item[end + 1 :]
        elif c == ')':
            depth -= 1
        i += 1
    return item


def copy_item(item: str, b: PanelBoard) -> str:
    """One top-level board item moved by the board's offset, its references and nets prefixed, new uuids."""
    k = kind(item)
    if k == 'footprint':
        item = _shift_footprint(item, b.dx, b.dy)
        item = re.sub(
            r'\(property "Reference" "([^"]*)"',
            lambda m: f'(property "Reference" "{b.prefix}{m.group(1)}"',
            item,
            count=1,
        )
    elif k == 'zone':
        item = _shift(item, b.dx, b.dy, ('xy',))
        item = re.sub(r'\(name "([^"]*)"\)', lambda m: f'(name "{b.prefix}{m.group(1)}")', item)
    else:
        item = _shift(item, b.dx, b.dy, ('start', 'end', 'mid', 'center', 'at', 'xy'))
    if b.prefix:
        item = re.sub(r'\(net "([^"]+)"\)', lambda m: f'(net "{b.prefix}{m.group(1)}")', item)
        item = re.sub(r'\(net_name "([^"]+)"\)', lambda m: f'(net_name "{b.prefix}{m.group(1)}")', item)
    return re.sub(r'\(uuid "[0-9a-f-]+"\)', lambda m: f'(uuid "{uuid.uuid4()}")', item)


def gr_line(a: Point, b: Point, layer: str = 'Edge.Cuts', width: float = 0.05) -> str:
    return (f'(gr_line (start {a[0]:.6f} {a[1]:.6f}) (end {b[0]:.6f} {b[1]:.6f}) (stroke (width {width}) (type default)) '
            f'(layer "{layer}") (uuid "{uuid.uuid4()}"))')  # fmt: skip


def hole(k: int, p: Point, diameter: float) -> str:
    return (
        f'(footprint "Panel:MouseBite_{diameter:g}mm" (layer "F.Cu") (uuid "{uuid.uuid4()}") (at {p[0]:.4f} {p[1]:.4f}) '
        f'(property "Reference" "MB{k}" (at 0 0 0) (layer "F.SilkS") (hide yes) (uuid "{uuid.uuid4()}") '
        f'(effects (font (size 0.5 0.5) (thickness 0.1)))) (attr board_only exclude_from_pos_files exclude_from_bom) '
        f'(pad "" np_thru_hole circle (at 0 0) (size {diameter:g} {diameter:g}) (drill {diameter:g}) '
        f'(layers "*.Cu" "*.Mask") (uuid "{uuid.uuid4()}")))'
    )


def outline_request(panel: Panel, tabs: Sequence[Report]) -> Report:
    """What kicad_worker's 'panel-outline' needs: polygons in mm and the material rule."""
    gap = panel.gap
    return dict(
        mode='panel-outline',
        boards=[b.moved(b.outline) for b in panel.boards],
        tabs=[tab_polygon(t, gap) for t in tabs] if panel.tabs else [],
        channel=gap,
        box=panel_box(panel),
        probes=tab_probes(panel, tabs),
        material='frame' if panel.frame is not None else 'fill' if panel.fill else 'boards',
    )


def compose(panel: Panel, output: Path, outline: Report, tabs: Sequence[Report]) -> Path:
    """Write the panel board: the first board's header, every board's items moved and prefixed (their outer
    outlines dropped), cutouts, the panel outline, mouse-bite holes and V-cut lines; project files and 3D models."""
    output.mkdir(parents=True, exist_ok=True)
    first = panel.boards[0]
    children = top_level(first.source.read_text())
    keep = [c for c in children if kind(c) not in COPIED]
    for b in panel.boards:
        for item in top_level((b.copy or b.source).read_text()):
            if kind(item) in COPIED and not is_edge(item):
                keep.append(copy_item(item, b))
        for cut in b.cutouts:
            pts = b.moved(cut)
            keep += [gr_line(p, q) for p, q in zip(pts, pts[1:] + pts[:1])]
    for loop in outline['loops']:
        keep += [gr_line(tuple(p), tuple(q)) for p, q in zip(loop, loop[1:] + loop[:1])]
    if panel.tabs and panel.tabs.mousebites and isinstance(panel.separation, Channel):
        k = 0
        for tab in tabs:
            for p in bite_holes(tab, panel.gap, panel.tabs.mousebites):
                k += 1
                keep.append(hole(k, p, panel.tabs.mousebites.diameter))
    if isinstance(panel.separation, VCut):
        keep += [gr_line(a, b, panel.separation.layer, 0.1) for a, b in vcut_lines(panel)]
    path = output / f'{panel.name}.kicad_pcb'
    path.write_text('(kicad_pcb\n\t' + '\n\t'.join(keep) + '\n)\n')
    for suffix in ('.kicad_pro', '.kicad_prl', '.kicad_dru'):
        if first.source.with_suffix(suffix).is_file():
            shutil.copy2(first.source.with_suffix(suffix), path.with_suffix(suffix))
    for b in panel.boards:
        if (b.source.parent / 'fp-lib-table').is_file() and not (output / 'fp-lib-table').exists():
            shutil.copy2(b.source.parent / 'fp-lib-table', output / 'fp-lib-table')
        link_tree(b.source.parent / 'libraries', output / 'libraries')
    return path


def link_tree(source: Path, target: Path) -> None:
    """Copy a board's libraries/ (3D models, usually links into the asset cache): every link is made again
    relative to its new place (a link copied as it is points elsewhere one folder deeper), files are copied."""
    import os

    if not source.is_dir():
        return
    for path in source.rglob('*'):
        dest = target / path.relative_to(source)
        if path.is_symlink():
            real = (path.parent / os.readlink(path)).resolve()
            if not real.exists() or dest.exists() or dest.is_symlink():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(os.path.relpath(real, dest.parent))
        elif path.is_file() and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)


def drc(board: Path, boards: Sequence[PanelBoard] = ()) -> Report:
    """KiCad's DRC of the panel: {errors: {type: n}, unconnected: n, warnings: {type: n}, declared_overlaps: n}. The
    overlaps each board declares (under its prefix) are not errors, as in the board's own check."""
    from pcbdc.check import declared_overlap_errors
    from pcbdc.export import _kicad_cli

    report = board.with_suffix('.drc.json')
    subprocess.run([_kicad_cli(), 'pcb', 'drc', '--format', 'json', '--severity-all', '--units', 'mm', '-o', str(report),
                    str(board)], check=True, capture_output=True)  # fmt: skip
    data = json.loads(report.read_text())
    declared = []
    for b in boards:
        renamed = dict(
            name=b.design['name'],
            allowed_overlaps=b.design.get('allowed_overlaps', []),
            components=[dict(c, reference=b.prefix + c['reference']) for c in b.design['components']],
        )
        declared += declared_overlap_errors(renamed, data.get('violations', []))
    left = [v for v in data.get('violations', []) if v not in declared]
    count = lambda severity: dict(sorted(_counter(v['type'] for v in left if v.get('severity') == severity).items()))
    return dict(
        errors=count('error'),
        warnings=count('warning'),
        unconnected=len(data.get('unconnected_items', [])),
        declared_overlaps=len(declared),
    )


def _counter(values) -> dict:
    out: dict = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(definition: Path, output: Path, root: Path) -> Report:
    """Build the panel of a definition file into `output`: arrangement, tabs, outline (KiCad), board file, DRC and
    panel.json (what `pcbdc export` reads). Raises when the material falls apart or KiCad finds errors."""
    from pcbdc.check import KICAD_WORKER

    spec = importlib.util.spec_from_file_location(f'panel_{definition.stem}', definition)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = Panel(definition.stem, root)
    module.build(panel)
    if not panel.boards:
        raise ValueError(f'{definition}: no boards')
    refs = [b.prefix + p['ref'] for b in panel.boards for p in b.parts]
    clash = sorted({r for r in refs if refs.count(r) > 1})
    if clash:
        raise ValueError(f'references clash on the panel (choose prefixes): {clash[:10]}')
    output.mkdir(parents=True, exist_ok=True)
    for b in panel.boards:
        if b.rotation:  # KiCad turns a copy; the panel and its tab planning use the copy's parts
            b.copy = output / 'turned' / f'{b.name}-r{b.rotation}.kicad_pcb'
            b.copy.parent.mkdir(exist_ok=True)
            turn_request = b.copy.with_suffix('.request.json')
            turn_request.write_text(
                json.dumps(
                    dict(
                        mode='rotate',
                        board=str(b.source),
                        angle=b.rotation,
                        output=str(b.copy),
                        result=str(b.copy.with_suffix('.json')),
                    )
                )
                + '\n'
            )
            KICAD_WORKER.call(turn_request, 300)
            load_board(b)
    tabs, sides = plan_tabs(panel)
    request = output / 'panel-outline.request.json'
    result = output / 'panel-outline.json'
    request.write_text(json.dumps(dict(outline_request(panel, tabs), result=str(result))) + '\n')
    KICAD_WORKER.call(request, 300)
    outline = json.loads(result.read_text())
    idle = idle_tabs(panel, tabs, outline)
    if idle:  # waste joined to one piece only holds nothing: drop its tabs, and the piece is milled away
        tabs = [tab for k, tab in enumerate(tabs) if k not in idle]
        request.write_text(json.dumps(dict(outline_request(panel, tabs), result=str(result))) + '\n')
        KICAD_WORKER.call(request, 300)
        outline = json.loads(result.read_text())
    if outline['pieces'] != 1:
        raise ValueError(f'the panel falls apart into {outline["pieces"]} pieces: a board or waste piece without a '
                         f'tab (sides: {[s for s in sides if not s["placed"]]})')  # fmt: skip
    board = compose(panel, output, outline, tabs)
    held = support(panel, tabs, outline)
    checked = drc(board, panel.boards)
    x0, y0, x1, y1 = outline['bbox']
    manifest = dict(
        schema='pcbdc-panel/1', name=panel.name, definition=str(definition), definition_sha256=sha(definition),
        board=board.name, board_sha256=sha(board), size_mm=[round(x1 - x0, 3), round(y1 - y0, 3)],
        separation=dict(kind=type(panel.separation).__name__, **vars(panel.separation)),
        frame=vars(panel.frame) if panel.frame else None, fill=panel.fill,
        tabs=dict(vars(panel.tabs), mousebites=vars(panel.tabs.mousebites) if panel.tabs and panel.tabs.mousebites else None)
        if panel.tabs else None,
        boards=[dict(name=b.name, source=str(b.source), source_sha256=sha(b.source), prefix=b.prefix,
                     rotation=b.rotation, offset_mm=[round(b.dx, 6), round(b.dy, 6)]) for b in panel.boards],
        sides=sides, tab_count=len(tabs), support=held, drc=checked,
    )  # fmt: skip
    (output / 'panel.json').write_text(json.dumps(manifest, indent=1) + '\n')
    if checked['errors'] or checked['unconnected']:
        raise ValueError(f'panel DRC: {checked}')
    return manifest


# ---- Part 6: exporting a panel ----


def export_panel(
    folder: Path,
    output: Path,
    *,
    house='jlcpcb',
    quote_only=False,
    selections=None,
    add_source_assignments=False,
    assembly=None,
    orientations=None,
) -> Report:
    """The manufacturing package of a built panel (pcbdc.export.export with a panel directory): Gerber and drill
    files of the panel board, BOM and CPL of every board's assembled parts under its prefix, at the house's pose
    (orientations). The gate: the panel's DRC, and each board's own stored check as for a single board.
    assembly: one variant for every board with variants, or 'board=variant,board=variant'."""
    from pcbdc import export as ex
    from pcbdc import orient
    from pcbdc.project import Project, file_digest

    folder, output = Path(folder).resolve(), Path(output).resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ex.ExportError(f'Output exists and is not empty: {output}')
    manifest = json.loads((folder / 'panel.json').read_text())
    board = folder / manifest['board']
    rules = ex.HOUSES[house]
    reasons = []
    if sha(board) != manifest['board_sha256']:
        reasons.append('the panel board changed since it was built and checked')
    drc_result = manifest['drc']
    if drc_result['errors'] or drc_result['unconnected']:
        reasons.append(f'panel DRC: {drc_result}')
    variants = {}
    if assembly and '=' in assembly:
        variants = dict(item.split('=', 1) for item in assembly.split(','))
    selections = Path(selections) if selections else Project.open().selections
    data = json.loads(selections.read_text())
    orientation_path = Path(orientations) if orientations else selections.parent / 'orientations.json'
    records, poses, boards, orders = [], {}, [], []
    for entry in manifest['boards']:
        source = Path(entry['source'])
        if not source.is_file() or sha(source) != entry['source_sha256']:
            reasons.append(f'{entry["name"]}: its routed board changed or is missing ({source})')
            continue
        check_path = source.with_suffix('.check.json')
        check = json.loads(check_path.read_text()) if check_path.is_file() else {}
        reasons += [f'{entry["name"]}: {r}' for r in ex.gate(check, sha(source))]
        design, request = ex.load_design(source)
        orders += [f'{entry["name"]}: {line}' for line in ex.order_instructions(design)]
        population = variants.get(entry['name'], assembly if assembly and '=' not in assembly else None)
        plan = ex.assembly_records(design, data, add_source_assignments, population)
        data = plan['data']
        dx, dy = entry['offset_mm']
        for component, pose in zip(design['components'], request['poses']):
            x, y = turn((pose['x'], pose['y']), entry.get('rotation', 0))
            poses[entry['prefix'] + component['reference']] = dict(pose, x=x + dx * 1e6, y=y + dy * 1e6)
        for r in plan['records']:
            records.append(dict(r, ref=entry['prefix'] + r['ref'], board=entry['name']))
        boards.append(dict(name=entry['name'], prefix=entry['prefix'], imported=plan['imported'], assembly=population))
    if reasons and not quote_only:
        raise ex.ExportError('Export refused: ' + '; '.join(reasons) + '. Use --quote-only for a quote package.')
    reasons = reasons or (['asked for a quote-only export'] if quote_only else [])
    work = output.with_name(f'.{output.name}.partial')
    shutil.rmtree(work, ignore_errors=True)
    try:
        cli = ex._kicad_cli()
        commands = ex.fabrication(cli, board, work / 'fabrication', rules)
        target = work / 'positions.csv'
        ex._run([cli, 'pcb', 'export', 'pos', '--format', 'csv', '--units', 'mm', '--side', 'both', '--output',
                 str(target), str(board)])  # fmt: skip
        rows = {r['Ref']: r for r in csv.DictReader(io.StringIO(target.read_text()))}
        target.unlink()
        fitted = [r for r in records if r['category'] == 'assembly']
        wrong = [
            r['ref'] for r in fitted if r['ref'] not in rows or not ex._same_place(rows[r['ref']], poses[r['ref']])
        ]
        if wrong:
            raise ex.ExportError("panel positions differ from the boards' poses: " + ', '.join(wrong[:20]))
        cpl = ex.cpl_rows(fitted, rows, rules, orient.load(orientation_path))
        unverified = cpl.pop()
        if unverified and not quote_only:
            raise ex.ExportError(f'{len(unverified)} assembled parts have no decided house orientation: '
                                 + ', '.join(f'{ref} ({why})' for ref, why in unverified[:12]))  # fmt: skip
        if unverified:
            reasons.append(f'{len(unverified)} parts placed at KiCad angles without a decided house orientation')
        folder_out = work / 'assembly'
        folder_out.mkdir(parents=True)
        ex._csv(folder_out / 'bom.csv', rules.bom_columns, ex.bom_lines(fitted))
        ex._csv(folder_out / 'cpl.csv', rules.cpl_columns, cpl)
        inventory = [dict(zip(ex.INVENTORY, ex.inventory_row(r))) for r in records]
        ex._csv(folder_out / 'selected-parts.csv', [(c, c) for c in ex.INVENTORY], inventory)
        if quote_only:
            (work / 'QUOTE-ONLY.txt').write_text('FOR A PRICE QUOTE ONLY. NOT A MANUFACTURING RELEASE.\n\n'
                                                 + ''.join(f'- {r}\n' for r in reasons))  # fmt: skip
        if any(b['imported'] for b in boards):
            from pcbdc.compiler import atomic_write

            atomic_write(selections, (json.dumps(data, indent=2) + '\n').encode())
        ex.write_orders(work, orders)
        files = {str(p.relative_to(work)): file_digest(p) for p in sorted(work.rglob('*')) if p.is_file()}
        result = dict(
            schema='pcbdc-export/1', kind='panel', state='quote-only' if reasons else 'checked',
            meaning=ex.STATES['quote-only' if reasons else 'checked'], manufacturing_release=False, reasons=reasons,
            house=rules.name, panel=dict(name=manifest['name'], board=board.name, sha256=sha(board),
                                         size_mm=manifest['size_mm'], drc=drc_result),
            boards=boards, commands=[[('kicad-cli' if a == cli else 'BOARD' if a == str(board) else a) for a in c]
                                     for c in commands],
            assembly=dict(placements=len(fitted), bom_lines=len(ex.bom_lines(fitted)),
                          without_code=[r['ref'] for r in fitted if not r['part'].get('lcsc')],
                          imported=[b['prefix'] + r for b in boards for r in b['imported']],
                          manual=[r['ref'] for r in records if r['category'] == 'manual'],
                          excluded=[r['ref'] for r in records if r['category'] == 'excluded'],
                          orientations=dict(file=orientation_path.name, unverified=[ref for ref, _ in unverified])),
            files=files, **(dict(order_instructions=orders) if orders else {}),
        )  # fmt: skip
        (work / 'manifest.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
        if output.exists():
            output.rmdir()
        work.rename(output)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return result


# ---- Part 7: command line ----


def main(argv: Sequence[str] | None = None) -> int:
    """`pcbdc panel NAME -o OUT`: build the panel defined in the project's panels/NAME.py (or a .py path)."""
    from pcbdc.project import Project

    p = argparse.ArgumentParser(prog='pcbdc panel', description=__doc__.split('\n\n')[0])
    p.add_argument('name', help='panel definition: panels/NAME.py of the project, or a path to a .py file')
    p.add_argument('-o', '--output', type=Path, required=True, help='directory for the panel board and panel.json')
    a = p.parse_args(argv)
    root = Project.open().root
    definition = Path(a.name) if a.name.endswith('.py') else root / 'panels' / f'{a.name}.py'
    manifest = build(definition, a.output.resolve(), root)
    print(f'{manifest["board"]}: {manifest["size_mm"][0]} x {manifest["size_mm"][1]} mm, {len(manifest["boards"])} boards, '
          f'{manifest["tab_count"]} tabs, DRC {manifest["drc"]}')  # fmt: skip
    for s in manifest['sides']:
        if s['placed'] < s['asked']:
            print(
                f'  {s["board"]} -> {s["facing"]} at {s["start"]}, {s["length"]} mm: {s["placed"]} of {s["asked"]} tabs'
            )
    for name, s in manifest['support']['boards'].items():
        print(f'  {name}: {s["tabs"]} tabs, {s["tab_width_mm"]} mm on {s["sides"]} sides, lever {s["lever_ratio"]}'
              + ''.join(f'\n    WARNING {w}' for w in s['warnings']))  # fmt: skip
    idle = [w for w in manifest['support']['waste'] if not w['holds']]
    if idle:
        print(
            f'  {len(idle)} waste piece(s) held by one piece only (they hold nothing): '
            + ', '.join(str(w['bbox']) for w in idle)
        )
    return 0


if __name__ == '__main__':
    sys.exit(main())
