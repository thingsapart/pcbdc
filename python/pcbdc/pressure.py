# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Layout pressure: numbers that say, from the placed (and, when there is copper, the routed) board, where the
board is crowded and which pads are likely to get no way out. They are measured, not predicted by a model, and
each one names what it counts, so a person or an agent can check it on a picture.

    from pcbdc.pressure import Layout, measure, grid_text

    layout = Layout.from_records(design, scene)        # design.json and a scene (views.scene or a .scene.json)
    found = measure(layout)                            # {'grids', 'sides', 'stretch', 'board'}
    print('\\n'.join(grid_text(found['grids'][0], 'fill')))
    layout.corridor(pad)                               # what stands in front of a pad, nearest first

The measures, all from courtyard bounding boxes, pad boxes and copper:
  - per grid cell (2x2, or 4x2 / 2x4 by aspect, and 4x4): `fill` (courtyard area over board area), `pads` per
    cm2, `demand` (the shortest spanning length of the signal nets in the cell, times track pitch, over the cell's
    routing area on every routing layer), `free` (share of 1 mm bins with no courtyard);
  - per package side with at least four connected pads: `escape` (signal pads over the tracks that fit across
    the free part of a band in front of the side), `blocked` (pads facing, within 2.5 mm, the courtyard of a part
    that is not one of the package's cell members), `wrong` (pads whose net's other pads all lie behind the side);
  - local nets (at most four pads, one on a free part of at most four pads, one on a part of eight or more pads):
    `stretch`, the placed
    distance over the distance the two bodies would have side by side.

Parts
  1. Layout: placed geometry of a board as plain data (from records or from a candidate)
  2. What stands in front of a pad: corridor
  3. Grid measures
  4. Package sides: escape demand, blocked pads, wrong-side nets
  5. Local nets: stretch
  6. measure() and the text grids
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pcbdc.intent import body

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.engine import Candidate

Box = tuple[float, float, float, float]  # (x1, y1, x2, y2) in mm, board frame

# Corridor in front of a pad: how far out and how wide (either side of the pad axis), in mm.
CORRIDOR_MM, CORRIDOR_HALF_MM = 3.0, 0.9
# Tracks count as in front of a pad only this close to its axis (mm): beyond it they are the neighbours' own
# escapes, which run beside the pad.
FRONT_HALF_MM = 0.3
# A package side counts with this many connected pads; its escape band is this deep (mm).
SIDE_PADS, BAND_MM, BLOCK_MM = 4, 1.5, 2.5

# ---- Part 1: layout ----


def _rotate(x: float, y: float, degrees: float) -> tuple[float, float]:
    """Footprint frame to board frame, KiCad convention (as intent._turn, at any angle)."""
    t = math.radians(degrees)
    return x * math.cos(t) + y * math.sin(t), -x * math.sin(t) + y * math.cos(t)


@dataclass
class Layout:
    """A placed board as plain data, in mm: per part its reference, pose, courtyard box and whether it is fixed;
    per pad its centre, box, net and part; copper items; outline box; routing layer count; plane nets."""

    design: Mapping[str, Any]
    refs: list = field(default_factory=list)
    poses: list = field(default_factory=list)  # (x, y, degrees, bottom)
    bodies: list = field(default_factory=list)  # courtyard boxes
    fixed: list = field(default_factory=list)
    owner: dict = field(default_factory=dict)  # part -> owner part (design ownership)
    slot_of: dict = field(default_factory=dict)  # part -> owner whose cell slot it is
    pads: list = field(default_factory=list)  # (x, y)
    pad_boxes: list = field(default_factory=list)
    pad_net: list = field(default_factory=list)
    pad_part: list = field(default_factory=list)
    copper: list = field(default_factory=list)  # dicts in mm: x1 y1 x2 y2 width drill net layers
    board: Box = (0.0, 0.0, 0.0, 0.0)
    routing_layers: int = 2
    plane_nets: set = field(default_factory=set)
    net_names: list = field(default_factory=list)

    @classmethod
    def from_records(cls, design: Mapping[str, Any], scene: Mapping[str, Any]) -> Layout:
        """From design.json and a scene (views.scene of a candidate, or a saved .scene.json): poses, pad
        centres and copper in nanometres."""
        poses = [(p['x'] / 1e6, p['y'] / 1e6, p['angle_udeg'] / 1e6, bool(p['bottom'])) for p in scene['poses']]
        pads = [(p['x'] / 1e6, p['y'] / 1e6) for p in scene['pads']]
        copper = [
            dict(x1=c['x1'] / 1e6, y1=c['y1'] / 1e6, x2=c['x2'] / 1e6, y2=c['y2'] / 1e6, width=c['width_nm'] / 1e6,
                 drill=c['drill_nm'] / 1e6, net=c['net'], layers=c['layers'])
            for c in scene.get('copper', [])
        ]  # fmt: skip
        return cls.build(design, poses, pads, copper)

    @classmethod
    def from_candidate(cls, candidate: Candidate) -> Layout:
        """From a live candidate (its poses, pads and copper)."""
        scene = dict(
            poses=[p.dictionary() for p in candidate.poses()],
            pads=[dict(x=p.x, y=p.y) for p in candidate.pads()],
            copper=[c.dictionary() for c in candidate.copper()],
        )
        return cls.from_records(candidate.database.design, scene)

    @classmethod
    def build(cls, design: Mapping[str, Any], poses: Sequence, pads: Sequence, copper: Sequence = ()) -> Layout:
        """From poses (x, y, degrees, bottom) and pad centres in mm; copper optional."""
        import json

        comps, dpads = design['components'], design['pads']
        self = cls(design=design)
        self.refs = [c['reference'] for c in comps]
        self.poses = list(poses)
        self.fixed = [c['domain']['kind'] == 'Fixed' for c in comps]
        self.pads = list(pads)
        self.pad_net = [p['net'] for p in dpads]
        self.pad_part = [p['component'] for p in dpads]
        self.copper = list(copper)
        self.net_names = [n['name'] for n in design['nets']]
        self.plane_nets = {p['net'] for p in design.get('planes', [])}
        self.routing_layers = max(1, sum(1 for layer in design.get('layers', []) if layer.get('routing')))
        self.owner = {o['member']: o['owner'] for o in design.get('ownership', [])}
        intent = json.loads(design.get('intent_json') or '{}')
        number = {r: i for i, r in enumerate(self.refs)}
        for cell in intent.get('cells', []):
            for ref in cell['slots']:
                if ref in number and cell['owner'] in number:
                    self.slot_of[number[ref]] = number[cell['owner']]
        for i, c in enumerate(comps):
            x, y, degrees, bottom = self.poses[i]
            box = body(c, dpads)
            mirror = -1 if bottom and self._mirrored(c, i) else 1
            corners = [
                _rotate(mirror * px / 1e6, py / 1e6, degrees) for px in (box[0], box[2]) for py in (box[1], box[3])
            ]
            xs, ys = [x + a for a, _ in corners], [y + b for _, b in corners]
            self.bodies.append((min(xs), min(ys), max(xs), max(ys)))
        for i, p in enumerate(dpads):
            degrees = self.poses[p['component']][2] + p['angle_udeg'] / 1e6
            w, h = p['size']['x'] / 1e6, p['size']['y'] / 1e6
            if round(degrees / 90) % 2:
                w, h = h, w
            cx, cy = self.pads[i]
            self.pad_boxes.append((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
        xs = [v['x'] / 1e6 for v in design['outline']['vertices']]
        ys = [v['y'] / 1e6 for v in design['outline']['vertices']]
        self.board = (min(xs), min(ys), max(xs), max(ys))
        return self

    def _mirrored(self, component: Mapping[str, Any], i: int) -> bool:
        """Whether a bottom-side part's pads match its footprint mirrored in x (KiCad's flip)."""
        dpads = self.design['pads']
        x, y, degrees, _ = self.poses[i]
        error = {1: 0.0, -1: 0.0}
        for p in range(component['first_pad'], component['first_pad'] + component['pad_count']):
            local = dpads[p]['local']
            for m in error:
                dx, dy = _rotate(m * local['x'] / 1e6, local['y'] / 1e6, degrees)
                error[m] += abs(x + dx - self.pads[p][0]) + abs(y + dy - self.pads[p][1])
        return error[-1] < error[1]

    def pad_name(self, pad: int) -> str:
        return f'{self.refs[self.pad_part[pad]]}.{self.design["pads"][pad]["number"]}'

    def net_name(self, net: int) -> str:
        return self.net_names[net] if 0 <= net < len(self.net_names) else '-'

    def kind(self, part: int, of: int | None = None) -> str:
        """'fixed', 'cell member' (of any cell: it moves with its owner), 'owned' (by `of`) or 'free'."""
        if self.fixed[part]:
            return 'fixed'
        if part in self.slot_of:
            return 'cell member'
        if of is not None and self.owner.get(part) == of:
            return 'owned'
        return 'free'

    def side(self, pad: int) -> tuple[str, tuple[float, float]]:
        """The package side a pad sits on and its outward direction in the board frame: ('N'|'E'|'S'|'W', (ux,
        uy)) with y pointing down, so N is toward smaller y. A pad at the centre gets ('C', (0, 0))."""
        part = self.pad_part[pad]
        comp = self.design['components'][part]
        own = self.design['pads'][comp['first_pad'] : comp['first_pad'] + comp['pad_count']]
        lx, ly = self.design['pads'][pad]['local']['x'], self.design['pads'][pad]['local']['y']
        hx = max(abs(p['local']['x']) for p in own) or 1
        hy = max(abs(p['local']['y']) for p in own) or 1
        if math.hypot(lx / hx, ly / hy) < 0.5:
            return 'C', (0.0, 0.0)
        # The direction of the dominant axis, turned to the board frame and snapped to its nearest axis.
        local = (1.0 if lx > 0 else -1.0, 0.0) if abs(lx) / hx >= abs(ly) / hy else (0.0, 1.0 if ly > 0 else -1.0)
        _, _, degrees, bottom = self.poses[part]
        ux, uy = _rotate(-local[0] if bottom and self._mirrored(comp, part) else local[0], local[1], degrees)
        if abs(ux) >= abs(uy):
            return ('E', (1.0, 0.0)) if ux > 0 else ('W', (-1.0, 0.0))
        return ('S', (0.0, 1.0)) if uy > 0 else ('N', (0.0, -1.0))

    # ---- Part 2: what stands in front of a pad ----

    def corridor(
        self, pad: int, *, length: float = CORRIDOR_MM, half: float = CORRIDOR_HALF_MM, copper: bool = True
    ) -> list[Report]:
        """What stands in front of a pad, nearest first: other nets' vias, tracks and pads, and other parts'
        courtyards, met by a band from the pad centre outward (length mm long, +-half mm wide). Each row:
        {what: via|track|pad|part, name, net, out (mm from the pad centre outward), across (mm, lateral, + to
        the right of outward), kind (for a part: fixed, cell member, owned, free)}. The pad's own package and
        own net are left out; a centre pad or a pad of a two-pad part looks away from the part's centre."""
        _, (ux, uy) = self.side(pad)
        part, net = self.pad_part[pad], self.pad_net[pad]
        cx, cy = self.pads[pad]
        if ux == uy == 0:
            px, py = self.poses[part][:2]
            d = math.hypot(cx - px, cy - py)
            if d < 1e-6:
                return []
            ux, uy = (cx - px) / d, (cy - py) / d

        def frame(x: float, y: float) -> tuple[float, float]:
            dx, dy = x - cx, y - cy
            return dx * ux + dy * uy, -dx * uy + dy * ux

        def in_band(a: float, b: float, reach: float = 0.0) -> bool:
            return -reach <= a <= length + reach and abs(b) <= half + reach

        found = []
        top = not self.poses[part][3]
        if copper:
            for c in self.copper:
                if c['net'] == net or c['net'] < 0:
                    continue
                if c['drill'] > 0:
                    a, b = frame(c['x1'], c['y1'])
                    if in_band(a, b, c['width'] / 2) and a > 0:
                        found.append(dict(what='via', net=self.net_name(c['net']), out=a, across=b))
                    continue
                if not c['layers'] & (1 if top else 8):
                    continue
                best = None
                steps = max(1, int(math.hypot(c['x2'] - c['x1'], c['y2'] - c['y1']) / 0.05))
                for k in range(steps + 1):
                    t = k / steps
                    a, b = frame(c['x1'] + t * (c['x2'] - c['x1']), c['y1'] + t * (c['y2'] - c['y1']))
                    if in_band(a, b, c['width'] / 2) and a > 0 and (best is None or a < best[0]):
                        best = (a, b)
                if best and abs(best[1]) <= FRONT_HALF_MM:
                    found.append(dict(what='track', net=self.net_name(c['net']), out=best[0], across=best[1]))
        for other, box in enumerate(self.pad_boxes):
            if self.pad_part[other] == part or self.pad_net[other] == net and net >= 0:
                continue
            hit = self._box_in_band(box, frame, length, half)
            if hit:
                found.append(dict(what='pad', name=self.pad_name(other), net=self.net_name(self.pad_net[other]),
                                  out=hit[0], across=hit[1]))  # fmt: skip
        for other, box in enumerate(self.bodies):
            if other == part:
                continue
            hit = self._box_in_band(box, frame, length, half)
            if hit:
                found.append(dict(what='part', name=self.refs[other], kind=self.kind(other, part), out=hit[0],
                                  across=hit[1]))  # fmt: skip
        found.sort(key=lambda r: r['out'])
        for row in found:
            row['out'], row['across'] = round(row['out'], 2), round(row['across'], 2)
        return found

    @staticmethod
    def _box_in_band(box: Box, frame: Any, length: float, half: float) -> tuple[float, float] | None:
        """(nearest outward distance, lateral centre) where a board-frame box meets the band, or None."""
        corners = [frame(x, y) for x in (box[0], box[2]) for y in (box[1], box[3])]
        a1, a2 = min(c[0] for c in corners), max(c[0] for c in corners)
        b1, b2 = min(c[1] for c in corners), max(c[1] for c in corners)
        if a2 <= 0 or a1 >= length or b2 <= -half or b1 >= half:
            return None
        return max(a1, 0.0), (max(b1, -half) + min(b2, half)) / 2

    def pad_copper(self, pad: int) -> int:
        """How many copper items of the pad's own net touch the pad (box contact, vias inside it)."""
        net, box, count = self.pad_net[pad], self.pad_boxes[pad], 0
        for c in self.copper:
            if c['net'] != net:
                continue
            r = c['width'] / 2
            if _segment_box_distance(c, box) <= r + 1e-3:
                count += 1
        return count


def _segment_box_distance(c: Mapping[str, float], box: Box) -> float:
    """Distance from a segment (x1, y1)-(x2, y2) to a box, sampled at 50 um."""
    steps = max(1, int(math.hypot(c['x2'] - c['x1'], c['y2'] - c['y1']) / 0.05))
    best = math.inf
    for k in range(steps + 1):
        t = k / steps
        x, y = c['x1'] + t * (c['x2'] - c['x1']), c['y1'] + t * (c['y2'] - c['y1'])
        dx, dy = max(box[0] - x, 0, x - box[2]), max(box[1] - y, 0, y - box[3])
        best = min(best, math.hypot(dx, dy))
    return best


# ---- Part 3: grid measures ----


def grid_shapes(board: Box) -> list[tuple[int, int]]:
    """(columns, rows) of the grids: 2x2, or 4x2 / 2x4 when one side is at least 1.5 times the other, then 4x4."""
    w, h = board[2] - board[0], board[3] - board[1]
    first = (4, 2) if w >= 1.5 * h else (2, 4) if h >= 1.5 * w else (2, 2)
    return [first, (4, 4)]


def grid(layout: Layout, columns: int, rows: int) -> Report:
    """Measures of each cell of a columns x rows grid over the board's bounding box: fill, pads, demand, free,
    and opens (filled in by the caller). Cells are listed row by row from the top left."""
    x0, y0, x1, y1 = layout.board
    cw, ch = (x1 - x0) / columns, (y1 - y0) / rows
    cells = []
    pitch = _track_pitch(layout.design)
    demand = _net_lengths_by_cell(layout, columns, rows)
    for r in range(rows):
        for c in range(columns):
            box = (x0 + c * cw, y0 + r * ch, x0 + (c + 1) * cw, y0 + (r + 1) * ch)
            area = cw * ch
            covered = sum(_overlap(b, box) for b in layout.bodies)
            pads = sum(1 for (x, y) in layout.pads if box[0] <= x < box[2] and box[1] <= y < box[3])
            cells.append(dict(
                column=c, row=r, box=[round(v, 2) for v in box],
                fill=round(min(covered / area, 9.99), 3),
                pads=round(pads / (area / 100), 2),
                demand=round(demand.get((c, r), 0.0) * pitch / (area * layout.routing_layers), 3),
                free=round(_free_share(layout, box), 3),
                opens=0,
            ))  # fmt: skip
    return dict(columns=columns, rows=rows, cells=cells)


def _overlap(a: Box, b: Box) -> float:
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _free_share(layout: Layout, box: Box, step: float = 1.0) -> float:
    """Share of the 1 mm bins of a cell whose centre lies under no courtyard."""
    total = free = 0
    y = box[1] + step / 2
    while y < box[3]:
        x = box[0] + step / 2
        while x < box[2]:
            total += 1
            free += not any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in layout.bodies)
            x += step
        y += step
    return free / total if total else 0.0


def _track_pitch(design: Mapping[str, Any]) -> float:
    rules = design.get('rules', {})
    return (rules.get('track_width_nm', 127_000) + rules.get('clearance_nm', 127_000)) / 1e6


def _net_lengths_by_cell(layout: Layout, columns: int, rows: int) -> dict:
    """Length (mm) of each signal net's shortest spanning tree inside each cell, sampled at 0.25 mm. Plane nets
    leave out: they reach their plane by vias."""
    x0, y0, x1, y1 = layout.board
    cw, ch = (x1 - x0) / columns, (y1 - y0) / rows
    by_net = defaultdict(list)
    for i, net in enumerate(layout.pad_net):
        if net >= 0 and net not in layout.plane_nets:
            by_net[net].append(layout.pads[i])
    lengths = defaultdict(float)
    for points in by_net.values():
        for (ax, ay), (bx, by) in spanning_edges(points):
            d = math.hypot(bx - ax, by - ay)
            steps = max(1, int(d / 0.25))
            for k in range(steps):
                t = (k + 0.5) / steps
                x, y = ax + t * (bx - ax), ay + t * (by - ay)
                cell = (min(columns - 1, max(0, int((x - x0) / cw))), min(rows - 1, max(0, int((y - y0) / ch))))
                lengths[cell] += d / steps
    return lengths


def spanning_edges(points: Sequence[tuple[float, float]]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Edges of the shortest spanning tree of points (Prim, quadratic: nets are small)."""
    if len(points) < 2:
        return []
    inside, edges = {0}, []
    best = {i: (math.dist(points[0], points[i]), 0) for i in range(1, len(points))}
    while best:
        i = min(best, key=lambda k: best[k][0])
        edges.append((points[best[i][1]], points[i]))
        inside.add(i)
        del best[i]
        for j in best:
            d = math.dist(points[i], points[j])
            if d < best[j][0]:
                best[j] = (d, i)
    return edges


# ---- Part 4: package sides ----


def sides(layout: Layout) -> list[Report]:
    """One row per package side with at least SIDE_PADS connected signal pads: part, side, pads, escape
    (pads over free channels), blocked (pads facing, within BLOCK_MM, the courtyard of a part that is not one of
    the package's cell members), wrong (pads whose net
    lies behind the side), with the names of the blocked and wrong pads (first eight)."""
    rows = []
    by_side = defaultdict(list)
    for pad, net in enumerate(layout.pad_net):
        if net < 0 or net in layout.plane_nets:
            continue
        part = layout.pad_part[pad]
        comp = layout.design['components'][part]
        if comp['pad_count'] < 2 * SIDE_PADS:
            continue
        side, _ = layout.side(pad)
        if side != 'C':
            by_side[(part, side)].append(pad)
    members = defaultdict(list)
    for pad, net in enumerate(layout.pad_net):
        if net >= 0:
            members[net].append(pad)
    for (part, side), pads in sorted(by_side.items()):
        if len(pads) < SIDE_PADS:
            continue
        blocked = [p for p in pads if _facing(layout, p)]
        wrong = [p for p in pads if _behind(layout, p, members[layout.pad_net[p]])]
        rows.append(dict(
            part=layout.refs[part], side=side, pads=len(pads),
            escape=round(len(pads) / max(_channels(layout, part, side, pads), 0.5), 2),
            blocked=len(blocked), wrong=len(wrong),
            blocked_pads=[layout.pad_name(p) for p in blocked][:8], wrong_pads=[layout.pad_name(p) for p in wrong][:8],
        ))  # fmt: skip
    rows.sort(key=lambda r: (-(r['blocked'] + r['escape']), r['part'], r['side']))
    return rows


def _facing(layout: Layout, pad: int) -> bool:
    """Whether a part that is not one of the package's own cell members faces the pad within BLOCK_MM."""
    rows = layout.corridor(pad, length=BLOCK_MM, half=0.3, copper=False)
    return any(r['what'] == 'part' and r['kind'] != 'cell member' for r in rows)


def _channels(layout: Layout, part: int, side: str, pads: Sequence[int]) -> float:
    """Tracks that fit across the free part of a BAND_MM band in front of a package side: the side's length
    minus what other courtyards cover of the band, over the track pitch (one routing layer: the pads' own)."""
    xs = [layout.pads[p][0] for p in pads]
    ys = [layout.pads[p][1] for p in pads]
    b = layout.bodies[part]
    if side in ('N', 'S'):
        lo, hi = min(xs) - 0.5, max(xs) + 0.5
        band = (lo, b[1] - BAND_MM, hi, b[1]) if side == 'N' else (lo, b[3], hi, b[3] + BAND_MM)
        covered = _covered_span([(max(o[0], lo), min(o[2], hi)) for i, o in enumerate(layout.bodies)
                                 if i != part and _overlap(o, band) > 0])  # fmt: skip
    else:
        lo, hi = min(ys) - 0.5, max(ys) + 0.5
        band = (b[0] - BAND_MM, lo, b[0], hi) if side == 'W' else (b[2], lo, b[2] + BAND_MM, hi)
        covered = _covered_span([(max(o[1], lo), min(o[3], hi)) for i, o in enumerate(layout.bodies)
                                 if i != part and _overlap(o, band) > 0])  # fmt: skip
    return max(0.0, (hi - lo) - covered) / _track_pitch(layout.design)


def _covered_span(spans: Iterable[tuple[float, float]]) -> float:
    total, end = 0.0, -math.inf
    for a, b in sorted(s for s in spans if s[1] > s[0]):
        if b > end:
            total += b - max(a, end)
            end = b
    return total


def _behind(layout: Layout, pad: int, others: Sequence[int]) -> bool:
    """Whether every other pad of the pad's net lies behind its side (more than 90 degrees from outward)."""
    _, (ux, uy) = layout.side(pad)
    rest = [o for o in others if layout.pad_part[o] != layout.pad_part[pad]]
    if not rest:
        return False
    cx, cy = layout.pads[pad]
    px, py = layout.poses[layout.pad_part[pad]][:2]
    return all((layout.pads[o][0] - px) * ux + (layout.pads[o][1] - py) * uy < (cx - px) * ux + (cy - py) * uy - 0.5
               for o in rest)  # fmt: skip


# ---- Part 5: local nets ----


def stretch(layout: Layout, limit: int = 12) -> list[Report]:
    """Local nets placed far apart, worst first: nets of at most four pads with a pad on a free part of at most
    four pads. Each row: net, part (the free one), to (the part it serves: the one with the most pads), mm
    (placed pad distance), side_by_side (mm: the distance their bodies would allow), stretch, and side (the
    package side of the served pin and whether the free part sits behind it)."""
    by_net = defaultdict(list)
    for pad, net in enumerate(layout.pad_net):
        if net >= 0 and net not in layout.plane_nets:
            by_net[net].append(pad)
    comps = layout.design['components']
    rows = []
    for net, pads in by_net.items():
        if not 2 <= len(pads) <= 4:
            continue
        free = [p for p in pads if not layout.fixed[layout.pad_part[p]] and comps[layout.pad_part[p]]['pad_count'] <= 4]
        if not free:
            continue
        served = max(pads, key=lambda p: comps[layout.pad_part[p]]['pad_count'])
        if layout.pad_part[served] == layout.pad_part[free[0]] or comps[layout.pad_part[served]]['pad_count'] < 8:
            continue
        mine = free[0]
        mm = math.dist(layout.pads[mine], layout.pads[served])
        a = layout.bodies[layout.pad_part[mine]]
        near = 0.5 * (min(a[2] - a[0], a[3] - a[1]) + 0.5)  # half the small body plus a little clearance
        side, (ux, uy) = layout.side(served)
        px, py = layout.poses[layout.pad_part[served]][:2]
        mx, my = layout.pads[mine]
        behind = side != 'C' and (mx - px) * ux + (my - py) * uy < 0
        ideal = max(near + 0.4, 1.0)
        if mm < 4.0:
            continue
        rows.append(dict(net=layout.net_name(net), part=layout.refs[layout.pad_part[mine]],
                         to=layout.pad_name(served), mm=round(mm, 1), side_by_side=round(ideal, 1),
                         stretch=round(mm / ideal, 1), side=side, behind=behind))  # fmt: skip
    rows.sort(key=lambda r: -r['mm'])
    return rows[:limit]


# ---- Part 6: measure() and the text grids ----


def measure(layout: Layout, opens: Iterable[tuple[float, float]] = ()) -> Report:
    """Every measure of a layout: grids (with the opens counted per cell when given as positions in mm),
    package sides, stretched local nets, and the board totals (fill, free, parts, pads)."""
    opens = list(opens)
    grids = []
    for columns, rows in grid_shapes(layout.board):
        g = grid(layout, columns, rows)
        x0, y0, x1, y1 = layout.board
        for x, y in opens:
            c = min(columns - 1, max(0, int((x - x0) / ((x1 - x0) / columns))))
            r = min(rows - 1, max(0, int((y - y0) / ((y1 - y0) / rows))))
            g['cells'][r * columns + c]['opens'] += 1
        grids.append(g)
    area = (layout.board[2] - layout.board[0]) * (layout.board[3] - layout.board[1])
    return dict(
        board=dict(
            fill=round(sum(_overlap(b, layout.board) for b in layout.bodies) / area, 3),
            free=round(_free_share(layout, layout.board), 3), parts=len(layout.refs), pads=len(layout.pads),
            mm=[round(layout.board[2] - layout.board[0], 1), round(layout.board[3] - layout.board[1], 1)],
        ),
        grids=grids,
        sides=sides(layout),
        stretch=stretch(layout),
        scope='courtyard bounding boxes, pad boxes and pad-to-pad spanning lengths; a screening estimate, not a '
        'routability proof',
    )  # fmt: skip


MEASURE_WORDS = dict(fill='courtyard fill %', pads='pads / cm2', demand='routing demand %', free='free area %',
                     opens='opens')  # fmt: skip


def grid_text(g: Mapping[str, Any], key: str, extra: str | None = None) -> list[str]:
    """A grid as text lines: one row per grid row, the value of `key` per cell (percent for shares) and, with
    `extra`, that value in brackets; the top row first, columns labelled by their x range (mm)."""
    percent = lambda k: k in ('fill', 'demand', 'free')
    show = lambda c, k: round(100 * c[k]) if percent(k) else c[k]
    width = 11 if extra else 9
    title = MEASURE_WORDS.get(key, key) + (f' ({MEASURE_WORDS.get(extra, extra)})' if extra else '')
    head = f'{title:<24}' + ''.join(
        f'{"x" + str(round(g["cells"][c]["box"][0])) + "-" + str(round(g["cells"][c]["box"][2])):>{width}}'
        for c in range(g['columns'])
    )
    lines = [head]
    for r in range(g['rows']):
        cells = g['cells'][r * g['columns'] : (r + 1) * g['columns']]
        label = f'y{round(cells[0]["box"][1])}-{round(cells[0]["box"][3])}'
        values = ''.join(f'{str(show(c, key)) + (f" ({show(c, extra)})" if extra else ""):>{width}}' for c in cells)
        lines.append(f'{label:<24}{values}')
    return lines


def top_cells(g: Mapping[str, Any], key: str, count: int = 3) -> list[Report]:
    """The cells with the highest `key`, highest first."""
    return sorted(g['cells'], key=lambda c: -c[key])[:count]
