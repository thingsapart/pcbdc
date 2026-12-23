# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The physical facts of a board: outline, stackup, fabrication limits, planes and keep-out regions.

A board file builds these values and hands them to `Board`; every `to_dict()` validates what it returns, so a
wrong outline or an impossible via fails where it is declared.

    from pcbdc.physical import Outline, Stackup, Fabrication, Exclusion, rectangle

    outline = Outline(rectangle(0, 0, 40, 30), corner_radius=2)
    stackup = Stackup(4, routing_layers=('F.Cu', 'B.Cu'), copper_oz=(1, 0.5, 0.5, 1))
    fabrication = Fabrication(clearance=0.15, track_width=0.15)
    antenna = Exclusion(rectangle(30, 0, 40, 8), kind='copper', reason='Antenna keep-out')

All lengths are millimetres. This module imports only the standard library, because the checker that runs under
KiCad's own Python loads it too.

Parts:
  1. What the board is made of: Outline, Stackup, Fabrication
  2. Declarations on the board: Plane, Exclusion, PackageGeometry
  3. Per-net and per-layer routing policy: neck_minimums, trunk_minimums, directional_settings
  4. Polygon helpers: rectangle, round_corners, validate_loop, inside, intersects, contains_courtyard
  5. IPC-2221 ampacity: ipc2221_current, ipc2221_width, ipc2221_rise, rating
  6. Currents of the declared power tree: power_forests, mode_flows, trunk_flows
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
import math
from typing import TYPE_CHECKING, Any, List, Tuple, Union

if TYPE_CHECKING:
    from pcbdc.board import Layer, Point, Report

# A closed polygon the helpers below can slice and concatenate: a list or a tuple of points.
# Written with typing.Union: this file is also loaded by KiCad's own Python, which can be as old as 3.9.
Loop = Union[List[Tuple[float, float]], Tuple[Tuple[float, float], ...]]

# ---- Part 1: what the board is made of ----


@dataclass(frozen=True)
class Outline:
    """Board outline (outer loop) and cutouts, in mm.

    Rounding: give a vertex as (x, y, r) to fillet that corner with radius r, or set `corner_radius`
    (every outer corner without its own r) and `cutout_radius` (every cutout corner without its own r).
    The loops are rounded on construction (arcs sampled to `arc_tolerance`), so `outer` and `cutouts`
    always hold plain (x, y) vertices; `rounding` records what was asked for."""

    outer: tuple
    cutouts: tuple = ()
    corner_radius: float = 0.0
    cutout_radius: float = 0.0
    arc_tolerance: float = 0.01
    rounding: tuple = ()

    def __post_init__(self) -> None:
        loops = [self.outer, *self.cutouts]
        if not (self.corner_radius or self.cutout_radius or any(len(p) > 2 for loop in loops for p in loop)):
            return
        asked = tuple(
            dict(
                loop='outer' if i == 0 else f'cutout {i - 1}',
                default_mm=self.corner_radius if i == 0 else self.cutout_radius,
                vertices={j: float(p[2]) for j, p in enumerate(loop) if len(p) > 2},
            )
            for i, loop in enumerate(loops)
        )
        object.__setattr__(self, 'outer', round_corners(self.outer, self.corner_radius, self.arc_tolerance))
        object.__setattr__(
            self, 'cutouts', tuple(round_corners(h, self.cutout_radius, self.arc_tolerance) for h in self.cutouts)
        )
        object.__setattr__(self, 'corner_radius', 0.0)
        object.__setattr__(self, 'cutout_radius', 0.0)
        object.__setattr__(self, 'rounding', self.rounding + asked)

    def to_dict(self) -> Report:
        """The outline as plain data {outer, cutouts}, after checking that every cutout lies inside the
        outer loop and apart from the others."""
        outer = validate_loop(self.outer)
        holes = [validate_loop(h) for h in self.cutouts]
        for i, hole in enumerate(holes):
            if not all(inside(p, outer, False) for p in hole) or any(
                intersects(a, b, c, d) for a, b in edges(hole) for c, d in edges(outer)
            ):
                raise ValueError('Cutout must lie strictly inside outline')
            for other in holes[:i]:
                if (
                    any(inside(p, other) for p in hole)
                    or any(inside(p, hole) for p in other)
                    or any(intersects(a, b, c, d) for a, b in edges(hole) for c, d in edges(other))
                ):
                    raise ValueError('Cutouts overlap or touch')
        return dict(outer=outer, cutouts=holes)


@dataclass(frozen=True)
class Stackup:
    """Copper layers of the board: how many, which of them carry routed tracks, and their thicknesses.

    Layers are named as in KiCad: 'F.Cu', 'In1.Cu', ..., 'B.Cu'. `routing_layers` defaults to all of them; leave
    a layer out to keep it for planes. `copper_oz` gives one copper weight per layer (oz/ft2) and
    `dielectric_mm` the insulation between neighbouring layers from top to bottom (a common 1.6 mm 4-layer
    build: 0.2104, 1.065, 0.2104); both are optional and feed the current and reference-plane checks.

    The materials are optional too, for impedance and field calculations: `dielectric_er`, the relative permittivity
    of each dielectric in the order of `dielectric_mm` (FR-4 about 4.2 to 4.6 at 1 GHz, from the maker's laminate
    data), `loss_tangent` of each (FR-4 about 0.02), and the solder mask's thickness `mask_mm` over the outer copper
    and relative permittivity `mask_er` (about 3.3 to 4). They appear in to_dict() only when stated."""

    copper_layers: int
    thickness_mm: float = 1.6
    routing_layers: tuple = ()
    copper_oz: tuple = ()
    dielectric_mm: tuple = ()
    dielectric_er: tuple = ()
    loss_tangent: tuple = ()
    mask_mm: Union[float, None] = None
    mask_er: Union[float, None] = None

    def to_dict(self) -> Report:
        """The stackup as plain data with the layer names spelled out, after checking the counts and thicknesses."""
        if self.copper_layers < 2 or self.copper_layers > 32 or self.copper_layers % 2:
            raise ValueError('KiCad adapter supports even copper-layer counts from 2 to 32')
        if not math.isfinite(self.thickness_mm) or self.thickness_mm <= 0:
            raise ValueError('Invalid board thickness')
        copper = ['F.Cu'] + ['In%d.Cu' % i for i in range(1, self.copper_layers - 1)] + ['B.Cu']
        routing = list(self.routing_layers or copper)
        if len(set(routing)) != len(routing) or not set(routing) <= set(copper):
            raise ValueError('Routing layers must be unique enabled copper layers')
        weights = list(self.copper_oz)
        if weights and (
            len(weights) != len(copper)
            or any(not isinstance(w, (int, float)) or not math.isfinite(w) or w <= 0 for w in weights)
        ):
            raise ValueError('Specify one positive copper weight in oz/ft2 per copper layer')
        thickness = {layer: round(weight * 0.035, 6) for layer, weight in zip(copper, weights)}
        if thickness and sum(thickness.values()) + 0.02 >= self.thickness_mm:
            raise ValueError('Copper and solder mask leave no dielectric thickness')
        gaps = list(self.dielectric_mm)
        if gaps and (
            len(gaps) != len(copper) - 1
            or any(not isinstance(g, (int, float)) or not math.isfinite(g) or g <= 0 for g in gaps)
        ):
            raise ValueError(
                'Specify one positive dielectric thickness in mm between each pair of neighbouring copper layers'
            )
        if gaps and sum(gaps) + sum(thickness.values()) > self.thickness_mm * 1.1:
            raise ValueError('Dielectric and copper exceed the board thickness')
        data = dict(
            copper_layers=copper,
            routing_layers=routing,
            thickness_mm=self.thickness_mm,
            copper_thickness_mm=thickness,
            dielectric_mm=gaps,
        )
        data.update(self._materials(len(copper) - 1))
        return data

    def _materials(self, dielectrics: int) -> Report:
        """The stated materials as plain data, after checking them: one value per dielectric, each in its range."""
        found = {}
        for name, values, low, high in (
            ('dielectric_er', self.dielectric_er, 1.0, 20.0),
            ('loss_tangent', self.loss_tangent, 0.0, 0.2),
        ):
            values = list(values)
            if not values:
                continue
            if len(values) != dielectrics or any(
                not isinstance(v, (int, float)) or not math.isfinite(v) or not low <= v <= high for v in values
            ):
                raise ValueError(f'Specify one {name} between {low} and {high} per dielectric, top to bottom')
            found[name] = values
        if self.mask_mm is not None:
            if not isinstance(self.mask_mm, (int, float)) or not 0 < self.mask_mm < 0.2:
                raise ValueError('Solder mask thickness mask_mm is between 0 and 0.2 mm')
            found['mask_mm'] = self.mask_mm
        if self.mask_er is not None:
            if not isinstance(self.mask_er, (int, float)) or not 1.0 <= self.mask_er <= 10.0:
                raise ValueError('Solder mask permittivity mask_er is between 1 and 10')
            found['mask_er'] = self.mask_er
        return found


@dataclass(frozen=True)
class Fabrication:
    """What the board house can make, in mm: the floor for every track, gap, via and hole on the board."""

    clearance: float = 0.2
    track_width: float = 0.2
    via_diameter: float = 0.6
    via_drill: float = 0.3
    minimum_hole: float = 0.2
    hole_to_hole: float = 0.2
    pad_hole_to_hole: float = 0.2
    annular: float = 0.125
    board_edge: float = 0.2
    zone_min_thickness: float = 0.2

    def to_dict(self) -> dict[str, float]:
        """The limits as plain data, after checking that they are positive and that the via can be made."""
        data = asdict(self)
        if any(not math.isfinite(v) or v <= 0 for v in data.values()):
            raise ValueError('Fabrication dimensions must be finite and positive')
        if self.via_drill < self.minimum_hole or self.via_diameter + 1e-12 < self.via_drill + 2 * self.annular:
            raise ValueError('Via violates drill/annular fabrication limits')
        return data


# ---- Part 2: declarations on the board ----


@dataclass(frozen=True)
class Plane:
    """A copper pour on one layer for one net, in mm. Without `outline` it covers the whole board.

    `reserve_layer` keeps routed tracks of other nets off the layer. KiCad fills the pour when the board is
    exported; whether the fill really connects its pads is checked on the saved board, not assumed."""

    net: str
    layer: str
    name: str = ''
    outline: tuple | None = None
    holes: tuple = ()
    clearance_mm: float | None = None
    min_thickness_mm: float | None = None
    connection: str = 'thermal'
    thermal_gap_mm: float | None = None
    thermal_spoke_width_mm: float | None = None
    island_policy: str = 'remove_unconnected'
    priority: int = 0
    reserve_layer: bool = True
    prefer_access_vias: bool = False
    # Tracks of other nets on this layer inside the outline's bounding box cost this percentage of their length
    # (over 100): keeps a non-reserving reference patch from being cut. A cost, not a keep-out.
    route_cost_pct: int | None = None

    def to_dict(self) -> Report:
        """The pour as plain data, after checking its settings."""
        if (
            not self.net
            or not self.layer
            or self.connection not in ('thermal', 'solid')
            or self.island_policy not in ('remove_unconnected', 'keep')
        ):
            raise ValueError('Invalid plane net, layer, connection or island policy')
        if (
            type(self.priority) is not int
            or not 0 <= self.priority <= 2147483647
            or type(self.reserve_layer) is not bool
            or type(self.prefer_access_vias) is not bool
        ):
            raise ValueError('Invalid plane priority or routing reservation')
        if self.route_cost_pct is not None and (
            type(self.route_cost_pct) is not int or not 100 < self.route_cost_pct <= 2000 or self.reserve_layer
        ):
            raise ValueError('Plane route cost is 101-2000 % on a non-reserving plane')
        for value in (self.clearance_mm, self.min_thickness_mm, self.thermal_gap_mm, self.thermal_spoke_width_mm):
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError('Plane dimensions must be finite and positive')
        result = asdict(self)
        if not self.prefer_access_vias:
            result.pop('prefer_access_vias')
        if self.route_cost_pct is None:
            result.pop('route_cost_pct')
        return result


@dataclass(frozen=True)
class Exclusion:
    """A region where something is not allowed, with the reason. Pass it to `Board.exclude`.

    kind: 'component' (no parts), 'copper' (no copper on `layers`), 'rf' (neither, an antenna area) or
    'enclosure' (parts no taller than `maximum_height_mm`). side: 'F', 'B' or 'both'."""

    polygon: tuple
    kind: str
    reason: str
    side: str = 'both'
    layers: tuple = ()
    maximum_height_mm: float | None = None

    def to_dict(self) -> Report:
        """The region as plain data, after checking its kind, side and polygon."""
        if self.kind not in ('rf', 'copper', 'component', 'enclosure') or not self.reason:
            raise ValueError('Exclusion needs a supported kind and justification')
        if self.side not in ('F', 'B', 'both'):
            raise ValueError('Invalid exclusion side')
        if self.kind == 'enclosure' and (
            self.maximum_height_mm is None or not math.isfinite(self.maximum_height_mm) or self.maximum_height_mm < 0
        ):
            raise ValueError('Enclosure region needs a nonnegative height limit')
        return dict(asdict(self), polygon=validate_loop(self.polygon))


@dataclass(frozen=True)
class PackageGeometry:
    """The real body of a part in its footprint's own frame: outline, optional assembly envelope and
    height, with the drawing they come from as `source`. Pass it to `Board.geometry`."""

    body: tuple
    assembly: tuple = ()
    height_mm: float | None = None
    source: str = ''

    def to_dict(self) -> Report:
        """The body as plain data, after checking that it has a source and fits its assembly envelope."""
        body = validate_loop(self.body)
        assembly = validate_loop(self.assembly) if self.assembly else None
        if not self.source:
            raise ValueError('Package geometry needs a dimensional source')
        if self.height_mm is not None and (not math.isfinite(self.height_mm) or self.height_mm <= 0):
            raise ValueError('Invalid body height')
        if assembly and not contains_courtyard(body, dict(outer=assembly, cutouts=[])):
            raise ValueError('Body extends outside declared assembly envelope')
        return dict(body=body, assembly=assembly, height_mm=self.height_mm, source=self.source)


# ---- Part 3: per-net and per-layer routing policy ----


def layer_widths(
    value: dict[Layer, float], copper_layers: Collection[Layer], field: str, zero: bool = False
) -> dict[Layer, float]:
    """Validated {copper layer name: width mm} of a per-layer width policy (neck_min_mm, trunk_min_mm);
    zero=True also accepts 0 (no minimum on that layer)."""
    if not isinstance(value, dict) or not value:
        raise ValueError(f'{field} must map copper layer names to widths in mm')
    result = {}
    for layer, width in value.items():
        if layer not in copper_layers:
            raise ValueError(f'{field}: unknown copper layer {layer!r}')
        if (
            isinstance(width, bool)
            or not isinstance(width, (int, float))
            or not math.isfinite(width)
            or width < 0
            or (width == 0 and not zero)
        ):
            raise ValueError(f'{field}: {layer} width must be a {"non-negative" if zero else "positive"} number of mm')
        result[layer] = float(width)
    return result


def neck_minimums(value: dict[Layer, float], copper_layers: Collection[Layer]) -> dict[Layer, float]:
    """Validated per-layer minimum track widths (mm) of a net policy's neck_min_mm.

    {layer name: width}: on that layer no segment of the net, neck or trunk, may be
    narrower; where that width does not fit the router uses another layer or leaves
    the connection open. Layers without an entry keep the ordinary neck rule.
    """
    return layer_widths(value, copper_layers, 'neck_min_mm')


def trunk_minimums(value: dict[Layer, float], copper_layers: Collection[Layer]) -> dict[Layer, float]:
    """Validated per-layer minimum widths (mm) of a net policy's trunk_min_mm: copper outside pad necks.

    {layer name: width}: replaces the minimum derived from the power budget (pcbdc.annotations.trunk_minimums) on
    that layer; 0 removes it. Inside the neck zone of a pad narrower than the minimum the ordinary neck rule
    applies; elsewhere the router never lays the net narrower on that layer.
    """
    return layer_widths(value, copper_layers, 'trunk_min_mm', zero=True)


def directional_settings(data: Mapping[str, Any]) -> Report | None:
    """The checked board-wide layer direction preference of data['routing']['directional_layers'], or None.

    A soft preference (horizontal, vertical or neutral per routing layer, with a penalty and optional layer
    costs); the per-net layer and width policies still apply."""
    policy = data['routing'].get('directional_layers')
    if policy is None:
        return None
    stack = data['board']['stackup']
    directions = policy.get('directions', {})
    if not isinstance(directions, dict) or set(directions) != set(stack['routing_layers']):
        raise ValueError(
            'Directional routing must name every routing layer exactly once and must not include reserved planes'
        )
    if any(axis not in ('horizontal', 'vertical', 'neutral') for axis in directions.values()):
        raise ValueError('Directional axis must be horizontal, vertical or neutral')
    penalty = policy.get('penalty')
    if type(penalty) is not int or not 0 < penalty <= 10000:
        raise ValueError('Directional penalty must be an integer from 1 to 10000')
    costs = policy.get('layer_costs', {})
    if not isinstance(costs, dict) or not set(costs) <= set(stack['routing_layers']):
        raise ValueError('Directional layer costs must refer to routing layers')
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 1 <= v <= 1000
        for v in costs.values()
    ):
        raise ValueError('Directional layer costs must be finite multipliers from 1 to 1000')
    return dict(
        schema=1,
        scope='board-wide soft preference; hard net policies still apply',
        copper_layers=list(stack['copper_layers']),
        directions=dict(directions),
        penalty=penalty,
        layer_costs={l: costs.get(l, 1) for l in stack['routing_layers']},
    )


# ---- Part 4: polygon helpers ----


def rectangle(x1: float, y1: float, x2: float, y2: float) -> tuple[Point, Point, Point, Point]:
    """The four corners of an axis-aligned rectangle, as a polygon."""
    if x1 >= x2 or y1 >= y2:
        raise ValueError('Rectangle must have positive area')
    return ((x1, y1), (x2, y1), (x2, y2), (x1, y2))


def round_corners(points: Sequence[Sequence[float]], radius: float = 0.0, tolerance: float = 0.01) -> tuple[Point, ...]:
    """Closed polygon with tangent arcs at its corners, sampled as a polyline.

    A vertex is (x, y) or (x, y, r): r is that corner's fillet radius in mm, otherwise `radius` applies
    (0 keeps the corner sharp). Convex and concave corners are both filleted. Arcs are sampled so the
    chords stay within `tolerance` mm of the true arc (inscribed), so every polygon consumer (placement,
    checks, routing, KiCad export) sees the rounded board. A radius whose tangent points do not fit on
    the adjacent edges (shared with the neighbouring fillets) is an error, not silently reduced."""
    pts = [(float(p[0]), float(p[1])) for p in points]
    radii = [float(p[2]) if len(p) > 2 else float(radius) for p in points]
    n = len(pts)
    if n < 3 or not any(radii):
        return tuple(pts)
    if any(not math.isfinite(r) or r < 0 for r in radii):
        raise ValueError('Corner radius must be finite and non-negative')
    if tolerance <= 0:
        raise ValueError('Arc tolerance must be positive')
    unit = lambda a, b: ((b[0] - a[0]) / math.dist(a, b), (b[1] - a[1]) / math.dist(a, b))
    corners = []
    for i, (v, r) in enumerate(zip(pts, radii)):
        a, b = pts[i - 1], pts[(i + 1) % n]
        if math.dist(a, v) < 1e-9 or math.dist(v, b) < 1e-9:
            raise ValueError('Polygon vertices must be distinct; closing edge is implicit')
        u, w = unit(a, v), unit(v, b)
        turn = math.atan2(u[0] * w[1] - u[1] * w[0], u[0] * w[0] + u[1] * w[1])  # signed turning angle
        corners.append((u, w, turn, r * math.tan(abs(turn) / 2) if r and abs(turn) > 1e-9 else 0.0))
    for i in range(n):
        t, t_next = corners[i][3], corners[(i + 1) % n][3]
        if t + t_next > math.dist(pts[i], pts[(i + 1) % n]) + 1e-9:
            raise ValueError(
                f'Corner radii at vertices {i} and {(i + 1) % n} ({radii[i]:g}, {radii[(i + 1) % n]:g} mm) '
                'do not fit on their shared edge'
            )
    out = []
    for v, r, (u, w, turn, t) in zip(pts, radii, corners):
        if not t:
            out.append(v)
            continue
        p1 = (v[0] - u[0] * t, v[1] - u[1] * t)
        side = 1 if turn > 0 else -1
        c = (p1[0] - side * u[1] * r, p1[1] + side * u[0] * r)
        start = math.atan2(p1[1] - c[1], p1[0] - c[0])
        step = 2 * math.acos(max(-1.0, 1 - tolerance / r)) if tolerance < r else math.pi / 2
        k = max(1, math.ceil(abs(turn) / step))
        out += [
            (c[0] + r * math.cos(start + turn * j / k), c[1] + r * math.sin(start + turn * j / k)) for j in range(k + 1)
        ]
    result = []
    for q in out:
        q = (round(q[0], 6), round(q[1], 6))
        if not result or math.dist(q, result[-1]) > 1e-6:
            result.append(q)
    if math.dist(result[0], result[-1]) <= 1e-6:
        result.pop()
    return tuple(result)


def validate_loop(points: Iterable[Sequence[float]]) -> list[Point]:
    """The polygon as a list of (x, y) tuples, after checking it is finite, simple and has area."""
    points = [tuple(p) for p in points]
    if len(points) < 3 or any(len(p) != 2 or not all(math.isfinite(v) for v in p) for p in points):
        raise ValueError('Outline requires at least three finite XY vertices')
    if len(set(points)) != len(points):
        raise ValueError('Polygon vertices must be distinct; closing edge is implicit')
    segments = list(edges(points))
    for i, (a, b) in enumerate(segments):
        for j, (c, d) in enumerate(segments):
            if j > i + 1 and not (i == 0 and j == len(segments) - 1) and intersects(a, b, c, d):
                raise ValueError('Self-intersecting polygon')
    if abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in segments)) < 1e-8:
        raise ValueError('Zero-area polygon')
    return points


def edges(points: Loop) -> Iterator[tuple[Point, Point]]:
    """Pairs of neighbouring vertices of a closed polygon, the closing edge included."""
    return zip(points, points[1:] + points[:1])


def cross(a: Point, b: Point, c: Point) -> float:
    """Twice the signed area of triangle abc: positive when c lies to the left of a -> b."""
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def segment_distance(p: Point, a: Point, b: Point) -> float:
    """Distance from point p to segment ab."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length)) if length else 0
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def inside(p: Point, polygon: Loop, boundary: bool = True) -> bool:
    """Whether point p lies inside the polygon; a point on an edge counts as `boundary` says."""
    if any(segment_distance(p, a, b) < 1e-8 for a, b in edges(polygon)):
        return boundary
    result = False
    for a, b in edges(polygon):
        if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < (b[0] - a[0]) * (p[1] - a[1]) / (b[1] - a[1]) + a[0]:
            result = not result
    return result


def intersects(a: Point, b: Point, c: Point, d: Point) -> bool:
    """Whether segments ab and cd cross or touch."""
    if cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0:
        return True
    return (
        min(segment_distance(a, c, d), segment_distance(b, c, d), segment_distance(c, a, b), segment_distance(d, a, b))
        < 1e-8
    )


def contains_courtyard(shape: Loop, outline: Mapping[str, Any], overhang: float = 0) -> bool:
    """Whether polygon `shape` lies on the board {outer, cutouts}, allowed to pass the edge by `overhang` mm."""
    outer = outline['outer']
    for hole in outline['cutouts']:
        if (
            any(inside(p, hole) for p in shape)
            or any(inside(p, shape) for p in hole)
            or any(intersects(a, b, c, d) for a, b in edges(shape) for c, d in edges(hole))
        ):
            return False
    # Without an allowance, forbid proper crossings of a concave outer boundary.
    if overhang == 0 and any(
        cross(a, b, c) * cross(a, b, d) < -1e-12 and cross(c, d, a) * cross(c, d, b) < -1e-12
        for a, b in edges(shape)
        for c, d in edges(outer)
    ):
        return False
    # Sample edges as well as vertices for bounded overhang on concave outlines.
    for a, b in edges(shape):
        steps = max(1, math.ceil(math.dist(a, b) / 0.1)) if overhang else 2
        for i in range(steps + 1):
            p = (a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)
            if not inside(p, outer) and min(segment_distance(p, c, d) for c, d in edges(outer)) > overhang + 1e-8:
                return False
    return True


def placement_order(components: Iterable[Report]) -> list[Report]:
    """The components ordered so that every `Near` placement comes after its anchor (chains allowed)."""
    pending = list(components)
    result = []
    known = set()
    while pending:
        ready = [c for c in pending if c['placement']['kind'] != 'Near' or c['placement']['anchor'] in known]
        if not ready:
            raise ValueError('Missing or cyclic placement anchors: ' + ', '.join(c['ref'] for c in pending))
        for c in ready:
            result.append(c)
            known.add(c['ref'])
            pending.remove(c)
    return result


# ---- Part 5: IPC-2221 ampacity ----
#
# The width a track needs for a current, and the current a cross-section carries, after IPC-2221. Pure and
# standard library only: the compiler sizes power tracks with them before routing (annotations.trunk_minimums)
# and the power audit rates the saved copper with the same numbers. SI units (m, A, degrees C); widths in nm.


MIL2 = (25.4e-6) ** 2


def ipc2221_current(area_m2, rise_c, external):
    """IPC-2221 conductor bound I = k * dT^0.44 * A^0.725 (A in mil^2; k 0.048 external, 0.024 internal)."""
    return (0.048 if external else 0.024) * rise_c**0.44 * (area_m2 / MIL2) ** 0.725


def ipc2221_rise(current_a, area_m2, external):
    """Estimated copper rise (C) at current_a, the IPC-2221 curve inverted; 0 for no current."""
    return (
        (current_a / ((0.048 if external else 0.024) * (area_m2 / MIL2) ** 0.725)) ** (1 / 0.44)
        if current_a > 0
        else 0.0
    )


def ipc2221_width(current_a, rise_c, thickness_m, external, margin=0.0):
    """Track width (nm) whose IPC-2221 bound, derated by margin, carries current_a on a layer of the
    given copper thickness: the inverse of ipc2221_current (shared by the ampacity and width checks)."""
    if current_a <= 0:
        return 0.0
    area = MIL2 * ((current_a / (1 - margin)) / ((0.048 if external else 0.024) * rise_c**0.44)) ** (1 / 0.725)
    return area / thickness_m * 1e9


def positive(value, name, zero=False):
    """value as a float; raises unless it is a finite number above zero (or zero, when allowed)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or (not zero and value == 0)
    ):
        raise ValueError('Invalid ' + name)
    return float(value)


def rating(env, item):
    """(ambient_c, allowed rise, margin) of an ampacity requirement in a tree's power environment."""
    ambient = env.get('ambient_c', 40)
    rise = min(item.get('rise_c') or env.get('rise_c') or 20, positive(env['max_c'], 'max_c') - ambient)
    return ambient, rise, (env.get('margin', 0.0) if item.get('margin') is None else item['margin'])


# ---- Part 6: currents of the declared power tree ----
#
# A tree is dict(nodes, branches, modes, nominal_v, environment). A node is a source, junction or load at
# one pin; a branch goes from one node to another and is a wire (copper to be found on the board) or a
# converter (a part that changes the voltage or limits the current).


def power_forests(design):
    """((digest, forest), intent): the board's one declared power forest, as frozen by the compiler, and the
    design's intent. Raises when there is none or more than one."""
    import json

    intent = json.loads(design['intent_json'])
    found = []
    for item in intent.get('frozen_inputs', []):
        value = item.get('value', {}).get('routing', {}).get('power_tree')
        if value is not None:
            # The compiler binds the original bytes; preserve that identity, not
            # an unrelated reserialization as a substitute for the source hash.
            found.append((item['sha256'], value))
    if len(found) != 1 or not found[0][1].get('trees'):
        raise ValueError('Expected one nonempty frozen power-tree declaration')
    return found[0], intent


def storage_sinks(forest):
    """{tree name: set of (from, to) node ids} of charge (storage) sink branches, from the declared converters alone.

    A converter branch P->Q in one tree is a storage sink when another tree declares the reverse converter
    Q->P (the same part's bidirectional path, e.g. a charger's BATFET: SYS->BAT while charging, BAT->SYS
    from the cell). The other tree's source then also feeds the net of P, through P."""
    edges = {}
    for name, tree in forest.get('trees', {}).items():
        pins = {n['id']: (n['pin']['ref'], n['pin']['pin']) for n in tree['nodes'] if n.get('pin')}
        for b in tree['branches']:
            if b.get('kind') == 'converter' and b['from'] in pins and b['to'] in pins:
                edges.setdefault(name, []).append((pins[b['from']], pins[b['to']], (b['from'], b['to'])))
    out = {name: set() for name in forest.get('trees', {})}
    for name, items in edges.items():
        reverse = {(q, p) for other, rest in edges.items() if other != name for p, q, _ in rest}
        out[name] = {key for p, q, key in items if (p, q) in reverse}
    return out


def mode_flows(tree, mode, storage=None, detail=None):
    """Per-node currents of one tree in one mode.

    Returns (nodes by id, incoming branch per node, node order with loads before their supply, current per
    node, voltage per node, the largest current anywhere in the tree, capacity rows of the sources).

    storage: (from, to) node ids of charge sink branches (storage_sinks). A sink behind a converter with an
    input-current limit has the lowest priority: it takes min(declared, max(0, cap - other loads at the
    junction)); a load excess over the cap is supplied by the sink's second source through the sink's input node.
    detail (dict, filled when given): caps {node: capped supply A} for nodes on a capped chain, and
    storage {sink input node: dict(junction, cap_a, declared_a, charge_a, shortfall_a)}."""
    nodes, incoming, children, order = _power_topology(tree)
    currents = _demand(nodes, children, order, mode, {})
    roots = [key for key in nodes if key not in incoming]
    limited = [b for b in tree['branches'] if b.get('kind') == 'converter' and b.get('input_limit_a') is not None]
    sinks = [b for b in tree['branches'] if (b['from'], b['to']) in (storage or ())]
    sink_inputs = {b['from'] for b in sinks}
    scale, stored = _charge_within_caps(nodes, children, currents, limited if sinks else (), sinks, sink_inputs)
    if scale:
        currents = _demand(nodes, children, order, mode, scale)
    # The same limit bounds the converter's output current along its capped chain.
    caps = {}
    for branch in limited:
        cap = _output_cap(branch)
        for at in _capped_chain(branch, currents, children, sink_inputs):
            currents[at] = min(currents[at], cap)
            caps[at] = cap
    if detail is not None:
        detail.update(caps=caps, storage=stored)
    voltage = _node_voltages(tree, nodes, children, order, roots)
    # Bound every conductor current without assuming parallel current sharing.
    # Include authored branch envelopes even on zero-demand connector fanouts.
    envelope = max(
        [
            sum(currents[k] for k in roots),
            *currents.values(),
            *(positive(b.get('current_envelope_a', 0), 'branch envelope', True) for b in tree['branches']),
        ]
    )
    capacity = []
    for key in roots:
        limit = positive(nodes[key].get('capacity_by_mode', {}).get(mode, nodes[key]['capacity_a']), 'source capacity')
        capacity.append(dict(source=key, demand_a=currents[key], capacity_a=limit, ok=currents[key] <= limit))
    return nodes, incoming, order, currents, voltage, envelope, capacity


def _power_topology(tree):
    """(nodes by id, incoming branch per node, outgoing branches per node, node order with every node
    after the nodes it feeds). Raises unless the branches form a directed forest."""
    from collections import defaultdict

    nodes = {n['id']: n for n in tree['nodes']}
    if not nodes or len(nodes) != len(tree['nodes']):
        raise ValueError('Empty or duplicate power node set')
    incoming = {}
    children = defaultdict(list)
    for branch in tree['branches']:
        a, b = branch['from'], branch['to']
        if a not in nodes or b not in nodes or a == b or b in incoming:
            raise ValueError('Power topology must be a directed forest')
        incoming[b] = branch
        children[a].append(branch)
    order = []
    active = set()
    done = set()

    def visit(key):
        if key in active:
            raise ValueError('Cyclic power topology')
        if key in done:
            return
        active.add(key)
        for branch in children[key]:
            visit(branch['to'])
        active.remove(key)
        done.add(key)
        order.append(key)

    for key in nodes:
        visit(key)
    return nodes, incoming, children, order


def _drawn(branch, currents):
    """Current a branch draws from its supply node for the current at its far end."""
    value = currents[branch['to']]
    if branch.get('kind') == 'converter':
        efficiency = positive(branch['efficiency'], 'converter efficiency')
        if efficiency > 1:
            raise ValueError('Converter efficiency exceeds one')
        value *= positive(branch['output_v'], 'converter output') / (
            positive(branch['input_v'], 'converter input') * efficiency
        )
        # A converter with a regulated input-current limit (charger IINDPM) never draws more; the
        # excess load is supplied elsewhere (battery supplement) or throttled by the part.
        if branch.get('input_limit_a') is not None:
            value = min(value, positive(branch['input_limit_a'], 'input current limit'))
    elif branch.get('kind') not in (None, 'wire'):
        raise ValueError('Unsupported power branch kind')
    return value


def _demand(nodes, children, order, mode, scale):
    """Current into every node: its own load in this mode (times its scale, default 1) plus what its
    outgoing branches draw."""
    currents = {}
    for key in order:
        node = nodes[key]
        current = 0
        if node['kind'] == 'load':
            load = node.get('loads', {}).get(mode)
            if load is None:
                raise ValueError('Missing declared current mode for ' + key)
            current = max(
                positive(load['peak_a'], 'peak current', True),
                positive(load['continuous_a'], 'continuous current', True),
            ) * scale.get(key, 1.0)
        elif node['kind'] not in ('source', 'junction'):
            raise ValueError('Unsupported power node kind')
        for branch in children[key]:
            current += _drawn(branch, currents)
        currents[key] = current
    return currents


def _output_cap(branch):
    """Output current of a converter running at its input-current limit."""
    return branch['input_limit_a'] * branch['input_v'] * branch['efficiency'] / branch['output_v']


def _capped_chain(branch, currents, children, sink_inputs):
    """Nodes bounded by a limited converter: its output along the series chain up to and including the
    first junction with several live children (where other supply can join). A branch toward a storage
    sink's input stays live without load: the second source can join there."""
    at = branch['to']
    chain = [at]
    while True:
        # a parallel pin of the same part carries no load of its own
        live = [
            b for b in children[at] if currents[b['to']] > 1e-9 or b['to'] in sink_inputs or b['from'] in sink_inputs
        ]
        if len(live) != 1:
            return chain
        step = live[0]
        if step.get('kind') == 'converter' and step['input_v'] != step['output_v']:
            return chain
        at = step['to']
        chain.append(at)


def _subtree(children, key):
    out = [key]
    for b in children[key]:
        out += _subtree(children, b['to'])
    return out


def _wire_reach(children, key):
    out = [key]
    for b in children[key]:
        if b.get('kind') != 'converter':
            out += _wire_reach(children, b['to'])
    return out


def _charge_within_caps(nodes, children, currents, limited, sinks, sink_inputs):
    """Give each storage sink behind an input-limited converter only the supply the other loads leave.

    Returns (scale, stored): scale {load node: factor on its declared current} for the loads behind such
    sinks, and stored {sink input node: dict(junction, cap_a, declared_a, charge_a, shortfall_a)}."""
    scale = {}
    stored = {}
    for branch in limited:
        cap = _output_cap(branch)
        junction = _capped_chain(branch, currents, children, sink_inputs)[-1]
        reach = set(_wire_reach(children, junction))
        mine = [b for b in sinks if b['from'] in reach]
        if not mine:
            continue
        want = {(b['from'], b['to']): _drawn(b, currents) for b in mine}
        others = currents[junction] - sum(want.values())
        spare = max(0.0, cap - others)
        shortfall = max(0.0, others - cap)
        for b in mine:
            asked = want[(b['from'], b['to'])]
            take = min(asked, spare)
            spare -= take
            factor = take / asked if asked > 1e-12 else 1.0
            for key in _subtree(children, b['to']):
                if nodes[key]['kind'] == 'load':
                    scale[key] = factor
            stored[b['from']] = dict(
                junction=junction, cap_a=cap, declared_a=asked, charge_a=take, shortfall_a=shortfall
            )
            shortfall = 0.0  # the whole excess enters through the first sink's input node
    return scale, stored


def _node_voltages(tree, nodes, children, order, roots):
    """Nominal voltage of every node: the source voltage, changed only by converters."""
    voltage = {}
    for key in roots:
        if nodes[key]['kind'] != 'source':
            raise ValueError('Power root is not a source')
        voltage[key] = positive(tree['nominal_v'], 'source voltage')
    for key in reversed(order):
        for branch in children[key]:
            if (
                branch.get('kind') == 'converter'
                and abs(positive(branch['input_v'], 'converter input') - voltage[key]) > 1e-9
            ):
                raise ValueError('Converter nominal input disagrees with its supply')
            voltage[branch['to']] = (
                positive(branch['output_v'], 'converter output') if branch.get('kind') == 'converter' else voltage[key]
            )
    return voltage


def net_current_bounds(tree, incoming, currents, node_net):
    """KCL bound per net. Current enters a net's copper only at entry nodes
    (sources or converter outputs); resistive flows decompose into acyclic
    source-to-sink paths, so no conductor of the net carries more than the summed
    entry current. Authored branch envelopes on the net are also respected."""
    from collections import defaultdict

    bounds = defaultdict(float)
    for key, net in node_net.items():
        branch = incoming.get(key)
        if branch is None or branch.get('kind') == 'converter':
            bounds[net] += currents[key]
        elif node_net[branch['from']] != net:
            raise ValueError('Wire power branch crosses electrical nets')
    for branch in tree['branches']:
        if branch.get('kind') != 'converter' and branch.get('current_envelope_a') is not None:
            net = node_net[branch['to']]
            bounds[net] = max(bounds[net], positive(branch['current_envelope_a'], 'branch envelope', True))
    return dict(bounds)


def superposition_bounds(resistance, withdrawal):
    """Per-node drop bounds on one net fed at one entry.

    With the entry held at the source potential, drop_k = sum_j I_j G_kj, where
    G is the transfer resistance. Reciprocity and the maximum principle give
    0 <= G_kj <= min(G_kk, G_jj), and G_kk (the entry-to-k effective resistance)
    is at most any explicit path bound R_k (Rayleigh). Hence
    drop_k <= sum_j I_j min(R_k, R_j); exact on a single chain. A node without
    an explicit path has no bound (None)."""
    bounds = {}
    for k, rk in resistance.items():
        bounds[k] = (
            None
            if rk is None
            else sum(
                i * min(rk, math.inf if resistance.get(j) is None else resistance[j])
                for j, i in withdrawal.items()
                if i
            )
        )
    return bounds


def trunk_flows(witnesses, current, ancestors, override=None, cap=None, shortfall=None):
    """Per-object carried current on one net in one mode (trunk/branch model).

    witnesses {branch: object keys of its chosen path}, current {branch: amps}, ancestors {branch: set of
    same-net upstream branches}. An object carries the sum of the currents of the branches whose path
    passes through it; a branch whose same-net ancestor also passes through it is already included in
    that ancestor's current and is not added again, and each path counts an object once. An object with
    two or more contributing branches is trunk. override (power_trunk) replaces a trunk's sum with
    dict(amps=A) or scales it with dict(diversity=d); neither drops below the largest single contributor.
    Summing on one chosen path per branch is conservative where parallel copper would split the current.
    Energy conservation: cap (A) is the capped supply entering the net (a converter limited by its input
    current); shortfall {branch: A} is load excess over that cap entering at the branch's target from a
    second source (storage_sinks), already included in current[branch]. Copper the second source's current
    does not cross (shared by a shortfall branch and load branches, i.e. between the capped entry and the
    point where the loads leave) carries min(load sum, cap); other copper carries at most cap + shortfall.
    Returns {object: dict(carried_a, sum_a, contributors, trunk, override)}."""
    from collections import defaultdict

    shortfall = {k: v for k, v in (shortfall or {}).items() if v > 1e-12}
    users = defaultdict(set)
    for branch, objects in witnesses.items():
        for key in set(objects):
            users[key].add(branch)
    out = {}
    for key, branches in users.items():
        contributors = sorted(b for b in branches if not (ancestors.get(b, set()) & branches))
        total = sum(current.get(b, 0.0) for b in contributors)
        single = max((current.get(b, 0.0) for b in contributors), default=0.0)
        if cap is not None:
            via = [b for b in contributors if b in shortfall]
            if via and len(contributors) >= 2:
                total = min(total - sum(shortfall[b] for b in via), cap)
            elif not via:
                total = min(total, cap + sum(shortfall.values()))
        carried, applied = total, None
        if len(contributors) >= 2 and override:
            if override.get('amps') is not None:
                carried, applied = (max(override['amps'], single) if total > 0 else 0.0), 'amps'
            elif override.get('diversity') is not None:
                carried, applied = max(override['diversity'] * total, single), 'diversity'
        out[key] = dict(
            carried_a=carried, sum_a=total, contributors=contributors, trunk=len(contributors) >= 2, override=applied
        )
    return out


def trunk_overrides(intent):
    """{net: dict(amps=..) | dict(diversity=..)} from board.power_trunk declarations, validated."""
    out = {}
    for item in intent.get('power_trunks', []):
        net = item.get('net')
        if not isinstance(net, str) or not net or net in out:
            raise ValueError('Invalid or repeated power trunk override')
        amps, diversity = item.get('amps'), item.get('diversity')
        if (amps is None) == (diversity is None):
            raise ValueError('Power trunk override needs exactly one of amps or diversity: ' + net)
        if amps is not None:
            out[net] = dict(amps=positive(amps, 'trunk current'))
        else:
            value = positive(diversity, 'trunk diversity')
            if value > 1:
                raise ValueError('Power trunk diversity exceeds one: ' + net)
            out[net] = dict(diversity=value)
    return out
