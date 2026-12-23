# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Place fenced silkscreen rings beside orientation-sensitive pads.

    ring + fence beside a corner pad          beside a mid-side pad
         _____                                       ____
        | o                                         | o  |
        |   +--------                         ------+----+------
            |1  U12                                 |1   |

A ring sits outside the body; its fence opens towards the part. If no ring fits, a bracket hugs the marked pad.
Polarized parts (roles a and k) use the cathode, with a bar across the ring. Two-pad parts prefer an on-axis mark.
Parts are exempt when a quarter, half or three-quarter turn maps their copper onto itself and every pad onto
an equivalent pad (same number, same net or interchangeable role). Unknown models are marked unless pad numbers and nets establish
symmetry.

Placement keeps clear of pads and fab bodies, stays on the board and must be at least 0.2 mm closer to the marked
pad than any other pad. Neighbouring courtyard margins may be used; parts without space are reported.
Geometry uses millimetres, y down. No KiCad import: kicad_worker.add_pad1_marks draws the results.
See docs/manufacturing.md for user-facing behavior.

Parts
  1. Shapes: Box, the mark's sizes
  2. Which parts need a mark: symmetries of the pads, interchangeable pins
  3. Placing a mark: candidates, constraints, the fence
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

UNORDERED_ROLES = ('a', 'b')  # the two ends of a two-terminal part whose ends are interchangeable


# ---- Part 1: shapes ----


@dataclass(frozen=True)
class Box:
    """Axis-aligned rectangle, mm, y down."""

    x0: float
    y0: float
    x1: float
    y1: float

    def grown(self, d: float) -> 'Box':
        return Box(self.x0 - d, self.y0 - d, self.x1 + d, self.y1 + d)

    def meets(self, other: 'Box') -> bool:
        return self.x0 < other.x1 and other.x0 < self.x1 and self.y0 < other.y1 and other.y0 < self.y1

    def distance(self, x: float, y: float) -> float:
        dx = max(self.x0 - x, 0.0, x - self.x1)
        dy = max(self.y0 - y, 0.0, y - self.y1)
        return math.hypot(dx, dy)

    @property
    def centre(self) -> Tuple[float, float]:
        return (self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2


@dataclass(frozen=True)
class Size:
    """A mark's ring radius (to the line's centre), line width and the gap between ring and fence."""

    radius: float = 0.3
    width: float = 0.15
    gap: float = 0.15

    @property
    def half(self) -> float:  # half the fence square, to the line's centre
        return self.radius + self.width + self.gap


SIZES = (Size(), Size(0.22, 0.12, 0.12))  # tried in turn: the standard mark, then a compact one
PAD_CLEARANCE = 0.15  # silkscreen to exposed copper
EDGE_CLEARANCE = 0.3


@dataclass
class Part:
    """What placing a mark needs to know of one placed part, in board coordinates."""

    ref: str
    pads: List[Tuple[str, Box]]  # (number, copper box)
    body: Optional[Box] = None  # fab outline; None: the pads' box stands for it
    courtyard: Optional[Box] = None
    bottom: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    def pad_one(self) -> Optional[Box]:
        """The pad the mark points at: the cathode of a polarized part (extra['cathode'], from its circuit roles),
        else pad 1 (else the first number)."""
        numbers = [n for n, _ in self.pads if n]
        if not numbers:
            return None
        first = self.extra.get('cathode') if self.extra.get('cathode') in numbers else None
        first = first or ('1' if '1' in numbers else sorted(numbers, key=_natural)[0])
        return next(b for n, b in self.pads if n == first)

    def axis(self) -> Optional[Tuple[float, float]]:
        """For a part with two pad numbers: the unit direction from the other pad to the marked one (its long axis)."""
        one = self.pad_one()
        numbers = {n for n, _ in self.pads if n}
        if one is None or len(numbers) != 2:
            return None
        other = [b.centre for n, b in self.pads if n and b is not one and b.centre != one.centre]
        if not other:
            return None
        ox = sum(c[0] for c in other) / len(other)
        oy = sum(c[1] for c in other) / len(other)
        dx, dy = one.centre[0] - ox, one.centre[1] - oy
        length = math.hypot(dx, dy)
        return (dx / length, dy / length) if length > 1e-6 else None

    def outline(self) -> Box:
        if self.body is not None:
            return self.body
        boxes = [b for _, b in self.pads]
        return Box(
            min(b.x0 for b in boxes), min(b.y0 for b in boxes), max(b.x1 for b in boxes), max(b.y1 for b in boxes)
        )


def _natural(text: str) -> list:
    import re

    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', text)]


# ---- Part 2: which parts need a mark ----


def _turn(x: float, y: float, quarter: int) -> Tuple[float, float]:
    for _ in range(quarter % 4):
        x, y = -y, x
    return x, y


def needs_mark(
    pads: Sequence[Tuple[str, str, float, float, float, float]], roles: Optional[Dict[str, str]]
) -> Tuple[bool, str]:
    """(mark?, why) for a footprint's pads in its own frame: (number, net, x, y, w, h). roles: {pin number: circuit
    role} of its circuit device, or None without one. False only when some turn maps the copper onto itself and
    every pad onto an equivalent pad (same number, same net, or the other end of an unordered pair)."""
    if len(pads) < 2:
        return False, 'one pad'
    cx = sum(p[2] for p in pads) / len(pads)
    cy = sum(p[3] for p in pads) / len(pads)
    roles = roles or {}

    def equivalent(a, b) -> bool:
        if a[0] == b[0] or (a[1] and a[1] == b[1]):
            return True
        return {roles.get(a[0]), roles.get(b[0])} == set(UNORDERED_ROLES)

    for quarter in (2, 1, 3):
        mapped = True
        for p in pads:
            x, y = _turn(p[2] - cx, p[3] - cy, quarter)
            w, h = (p[5], p[4]) if quarter % 2 else (p[4], p[5])
            match = next(
                (q for q in pads if abs(q[2] - cx - x) < 0.02 and abs(q[3] - cy - y) < 0.02 and abs(q[4] - w) < 0.02
                 and abs(q[5] - h) < 0.02),
                None,
            )  # fmt: skip
            if match is None or not equivalent(p, match):
                mapped = False
                break
        if mapped:
            return False, f'a {90 * quarter}-degree turn gives the same part'
    return True, 'no turn gives the same part'


# ---- Part 3: placing a mark ----


@dataclass
class Mark:
    ref: str
    centre: Tuple[float, float]
    size: Size
    fence: List[Tuple[float, float, float, float]]  # line segments
    bar: Optional[Tuple[float, float, float, float]] = None  # the cathode bar inside the ring of a polarized part


def place(
    part: Part, others: Sequence[Part], edge: Optional[Box], step: float = 0.05, reach: float = 3.0
) -> Optional[Mark]:
    """The mark of `part`, or None when no spot meets every constraint (module docstring)."""
    one = part.pad_one()
    if one is None:
        return None
    body = part.outline()
    window = one.grown(reach + 1.5)  # only what can touch a candidate square matters
    own_pads = [b for _, b in part.pads]
    foreign = [b for o in others for _, b in o.pads if b.meets(window)]
    # Other parts' bodies are off limits; their courtyard margins are not (on a dense board courtyards touch, and
    # the fence and the nearest-pad rule tie the mark to its own part).
    # A part the house does not place (excluded from the position files: fitted by hand later) does not hide the
    # mark in the house's preview or on the assembled board as delivered.
    blocked = [o.body for o in others if o.body is not None and o.extra.get('placed', True) and o.body.meets(window)]
    ox, oy = one.centre
    axis = part.axis()

    def made(x, y, size):
        mark = Mark(part.ref, (x, y), size, fence(x, y, size, body))
        if part.extra.get('cathode') is not None and size.radius > 0:  # a bar across the ring, across the part's axis
            ux, uy = axis if axis else (x - body.centre[0], y - body.centre[1])
            length = math.hypot(ux, uy) or 1.0
            px, py = -uy / length * size.radius * 0.7, ux / length * size.radius * 0.7
            mark.bar = (x - px, y - py, x + px, y + py)
        return mark

    n = int(reach / step)
    # A two-pad part: the ring on its own axis beyond the marked pad first (it reads as the part's end, not a
    # neighbour's); then anywhere near the pad.
    along = ([] if axis is None else
             [(one.distance(ox + axis[0] * s, oy + axis[1] * s), ox + axis[0] * s, oy + axis[1] * s)
              for s in (k * step for k in range(1, n + 1))])  # fmt: skip
    candidates = sorted(
        ((one.distance(ox + i * step, oy + j * step), ox + i * step, oy + j * step)
         for i in range(-n, n + 1) for j in range(-n, n + 1)),
        key=lambda c: (round(c[0], 6), c[1], c[2]),
    )  # fmt: skip
    for size, pool in [(s, along) for s in SIZES] + [(s, candidates) for s in SIZES]:
        extent = size.half + size.width / 2
        for d_one, x, y in pool:
            square = Box(x - extent, y - extent, x + extent, y + extent)
            if square.meets(body):
                continue
            if any(square.meets(b.grown(PAD_CLEARANCE)) for b in own_pads + foreign):
                continue
            if any(square.meets(b) for b in blocked):
                continue
            if edge is not None and not (
                edge.x0 + EDGE_CLEARANCE <= square.x0 and square.x1 <= edge.x1 - EDGE_CLEARANCE
                and edge.y0 + EDGE_CLEARANCE <= square.y0 and square.y1 <= edge.y1 - EDGE_CLEARANCE
            ):  # fmt: skip
                continue
            nearest_other = min((b.distance(x, y) for b in own_pads + foreign if b is not one), default=1e9)
            if d_one + 0.2 > nearest_other:
                continue
            return made(x, y, size)
    return bracket(part, one, body, own_pads + foreign, blocked)


def bracket(part: Part, one: Box, body: Box, pads: Sequence[Box], blocked: Sequence[Box] = ()) -> Optional[Mark]:
    """Where no ring fits: a bracket around pad 1's copper on the sides away from the body (an L at a corner pad,
    three sides at a mid-side pad), each side kept only where it clears every other pad and every other part's
    body; None if none does. A
    Mark without a ring (size.radius 0)."""
    size = Size(0.0, 0.15, 0.0)
    d = PAD_CLEARANCE + size.width / 2  # the line's centre from pad 1's copper
    box = one.grown(d)
    cx, cy = body.centre
    px, py = one.centre
    horizontal = 'left' if px < cx else 'right'
    vertical = 'top' if py < cy else 'bottom'
    named = dict(
        left=(box.x0, box.y0, box.x0, box.y1), right=(box.x1, box.y0, box.x1, box.y1),
        top=(box.x0, box.y0, box.x1, box.y0), bottom=(box.x0, box.y1, box.x1, box.y1),
    )  # fmt: skip
    outside_x = one.x1 <= body.x0 + 1e-6 or one.x0 >= body.x1 - 1e-6  # pad 1 lies wholly beside the body
    outside_y = one.y1 <= body.y0 + 1e-6 or one.y0 >= body.y1 - 1e-6
    if outside_x and not outside_y:
        names = [horizontal, 'top', 'bottom']
    elif outside_y and not outside_x:
        names = [vertical, 'left', 'right']
    else:
        names = [horizontal, vertical]
    half = size.width / 2
    kept = []
    for name in names:
        x0, y0, x1, y1 = named[name]
        line = Box(min(x0, x1) - half, min(y0, y1) - half, max(x0, x1) + half, max(y0, y1) + half)
        if line.meets(body) or any(line.meets(b) for b in blocked):
            continue
        if any(line.meets(b.grown(PAD_CLEARANCE)) for b in pads if b is not one):
            continue
        kept.append(named[name])
    if not kept:
        return None
    return Mark(part.ref, one.centre, size, kept)


def fence(x: float, y: float, size: Size, body: Box) -> List[Tuple[float, float, float, float]]:
    """The sides of the square around the ring that face away from the body: an L beside a corner, three sides
    (open towards the body) beside an edge."""
    s = size.half
    left, right, top, bottom = x < body.x0, x > body.x1, y < body.y0, y > body.y1
    sides = dict(
        left=(x - s, y - s, x - s, y + s), right=(x + s, y - s, x + s, y + s),
        top=(x - s, y - s, x + s, y - s), bottom=(x - s, y + s, x + s, y + s),
    )  # fmt: skip
    if (left or right) and (top or bottom):
        names = ['left' if left else 'right', 'top' if top else 'bottom']
    elif left or right:
        names = ['left' if left else 'right', 'top', 'bottom']
    else:
        names = ['top' if top else 'bottom', 'left', 'right']
    return [sides[n] for n in names]
