# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The height of parts against clearance regions: what has to fit under a lid, a display or a neighbouring board.

    board.circuit.clearance('lid', rect=(30, 0, 60, 12), side='F', max_height_mm=2.0, reason='parts under the lid',
                            allow={'J1': 3.5})                 # one row: circuit:height:lid

The declaration records an enclosure Exclusion with its height limit and one requirement circuit:height:<region>;
the evaluator compares the maximum height of every fitted part that can lie in the region with what the region, or
its `allow`, grants. A part that is too high fails whatever the evidence; one without a height, or with a height
whose mechanical claim is not verified, is unverified.

A part's position is what the netlist knows of it (Netlist box): the point of a fixed placement (on a compiled
design also the pose a placement run pinned), the bounds of a placement domain, or nothing, in which case the part
can be anywhere. Around it lies the part's outline (Netlist body: the declared package body, else the courtyard of
a compiled footprint) at every rotation and side it may take; without an outline the origin alone is compared.

Parts
  1. Declaring a region: clearance
  2. Rows and the report section `clearances`
  3. One part against a region: where it can lie, how high it is
  4. Mutations for tests: move, to_side, package
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from pcbdc.board import DesignError
from pcbdc.circuit.contracts import row
from pcbdc.circuit.spec import evaluator, extension, report_section
from pcbdc.circuit.testing import _mutation
from pcbdc.intent import placed
from pcbdc.physical import Exclusion, edges, inside, intersects, rectangle

if TYPE_CHECKING:
    from pcbdc.board import Polygon, Rect, Report, RequirementClass
    from pcbdc.circuit.graph import Graph
    from pcbdc.circuit.spec import Spec
    from pcbdc.circuit.testing import Mutation

KEY = 'circuit_clearances'
_EXTENT = {
    'package body': 'body from its package geometry',
    'courtyard': 'body from its courtyard',
    'origin': 'origin only',
}


# ---- Part 1: declaring a region ----


@extension('clearance')
def clearance(
    spec: Spec,
    region: str,
    *,
    rect: Rect | None = None,
    polygon: Polygon | None = None,
    side: str = 'F',
    max_height_mm: float,
    reason: str,
    allow: Mapping[str, float] | None = None,
    cls: RequirementClass = 'hard',
) -> str:
    """Declare a clearance region: rect=(x1, y1, x2, y2) or polygon=, on side F, B or both. Every fitted part on
    that side that can lie in it is at most max_height_mm high; allow={ref: mm} grants single parts another
    limit. Returns the id circuit:height:<region>."""
    if (rect is None) == (polygon is None):
        raise DesignError(f'Clearance {region} takes rect= or polygon=')
    area = Exclusion(
        rectangle(*rect) if rect else tuple(map(tuple, polygon)),
        'enclosure',
        reason,
        side,
        maximum_height_mm=max_height_mm,
    )
    shape = area.to_dict()
    id = spec.declare(
        KEY,
        f'circuit:height:{region}',
        cls,
        f'{region}: parts on {side} at most {max_height_mm:g} mm high: {reason}',
        region=region,
        polygon=[list(point) for point in shape['polygon']],
        side=side,
        max_height_mm=max_height_mm,
        allow={spec.ref(ref): limit for ref, limit in (allow or {}).items()},
    )
    spec.board.exclude(area)
    return id


# ---- Part 2: rows and the report section ----


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per region: a height check for every fitted part on its side whose position can lie in it."""
    rows = []
    for item in items:
        checks = [
            _check(graph, item, ref)
            for ref, part in sorted(graph.parts.items())
            if part['populated']
            and item['side'] in ('both', part['side'])
            and _meets(_extent(part)[0], item['polygon'])
        ]
        rows.append(
            row(
                graph,
                item['id'],
                checks
                or [
                    dict(
                        what='height',
                        region=item['region'],
                        status='pass',
                        note=f'No fitted part can lie in {item["region"]}.',
                    )
                ],
                **{key: item[key] for key in ('region', 'polygon', 'side', 'max_height_mm', 'allow')},
            )
        )
    return rows


@report_section('clearances')
def section(subject: object, rows: Iterable[Report]) -> list[Report] | None:
    """Every part in each clearance region with its height, where the height is stated and what it is held to."""
    found = [
        dict(
            region=check['region'],
            part=check['ref'],
            side=check['side'],
            placement=check['placement'],
            extent=check['extent'],
            height_mm=check['height_mm'],
            source=check['source'],
            limit_mm=check['limit_mm'],
            excess_mm=check.get('excess_mm', ''),
            status=check['status'],
        )
        for r in rows
        if 'region' in r['evidence']
        for check in r['evidence']['checks']
        if 'ref' in check
    ]
    return found or None


# ---- Part 3: one part against a region ----


def _check(graph, item, ref):
    """One part against the region: fail when it is higher than the region (or its allowance) grants, whatever
    the evidence; unverified without a height or with one whose mechanical claim is not verified."""
    part, region = graph.parts[ref], item['region']
    limit = item['allow'].get(ref, item['max_height_mm'])
    height, source, claim = _height(graph, ref)
    check = dict(
        what='height',
        ref=ref,
        region=region,
        side=part['side'],
        placement=_where(part['box']),
        extent=_extent(part)[1],
        height_mm=height,
        source=source,
        limit_mm=limit,
        allowed=ref in item['allow'],
    )
    if height is None:
        reason = (
            f'{ref} ({_placement(part)}) can lie in {region} and has no height: give its device model height_mm=(nominal, '
            f"maximum) with mechanical evidence, or declare board.geometry('{ref}', PackageGeometry(..., height_mm=...))"
        )
        return dict(check, status='unverified', reason=reason, unverified=[dict(ref=ref, reason=reason)])
    if height > limit:
        fitted = part['fitted'] or {}
        excess = float(f'{height - limit:.6g}')
        return dict(
            check,
            excess_mm=excess,
            status='fail',
            reason=f'{ref} ({fitted.get("mpn") or fitted.get("lcsc") or part["value"]}, {_placement(part)}) is {height:g} mm high '
            f'({source}): {excess:g} mm over the {limit:g} mm {"allowed for it in" if check["allowed"] else "of"} {region}',
        )
    if claim and claim['status'] != 'verified':
        return dict(check, status='unverified', reason=claim['reason'], unverified=[claim])
    return dict(check, status='pass')


def _height(graph, ref):
    """(maximum height in mm, where it is stated, the mechanical claim it rests on or None) of a part: its device
    model's height_mm when that claim is verified for the part fitted, else the declared package geometry, else
    the device's height on its unverified claim; (None, None, None) without any."""
    device, package = graph.devices.get(ref), graph.parts[ref]['package']
    claim = graph.claim(ref, 'mechanical', ('height_mm',)) if device and device.height_mm else None
    if claim and (claim['status'] == 'verified' or not package):
        return device.height_mm[1], 'device model', claim
    return (package['height_mm'], f'package geometry: {package["source"]}', None) if package else (None, None, None)


def _extent(part):
    """(x0, y0, x1, y1) the part's outline can cover, or None (anywhere), and the outline used: its body at every
    rotation (a right angle: exact; else any) and, on the back, either mirror image, around every position of
    its box; the origin alone without a body."""
    box, body = part['box'], part['body']
    if body is None or box is None:
        return box, body['source'] if body else 'origin'
    x0, y0, x1, y1 = body['box']
    back = part['side'] == 'B'
    if any(a % 90 for a in part['rotations'] or [1]):
        r = max(math.hypot(x, y) for x in (x0, x1) for y in (y0, y1))
        local = [(-r, -r, r, r)]
    else:
        local = [
            placed(shape, 0, 0, sign * a)
            for shape in [body['box'], *([(-x1, y0, -x0, y1)] if back else [])]
            for a in part['rotations']
            for sign in ((1, -1) if back else (1,))
        ]
    return tuple(f(edge[i] for edge in local) + box[i] for i, f in enumerate((min, min, max, max))), body['source']


def _meets(box, polygon):
    """Whether a position within box (x0, y0, x1, y1; None: anywhere) can lie in the polygon, its edge included."""
    if box is None:
        return True
    x0, y0, x1, y1 = box
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return (
        any(inside(corner, polygon) for corner in corners)
        or any(x0 <= x <= x1 and y0 <= y <= y1 for x, y in polygon)
        or any(intersects(a, b, c, d) for a, b in edges(corners) for c, d in edges(polygon))
    )


def _where(box):
    if box is None:
        return 'not fixed'
    x0, y0, x1, y1 = box
    return f'at ({x0:g}, {y0:g})' if (x0, y0) == (x1, y1) else f'within ({x0:g}, {y0:g}) to ({x1:g}, {y1:g})'


def _placement(part):
    return f'{_where(part["box"])}, {_EXTENT[_extent(part)[1]]}'


# ---- Part 4: mutations for tests ----


def _part(ref, **fields):
    return _mutation(lambda netlist: netlist.parts[ref].update(fields))


def move(ref: str, x: float | None = None, y: float | None = None, rotation: float = 0) -> Mutation:
    """Mutation: the part is placed at (x, y) at a rotation in degrees; without a position, nothing fixes where it is."""
    return _part(ref, box=None if x is None else (x, y, x, y), rotations=None if x is None else [rotation])


def to_side(ref: str, side: str) -> Mutation:
    """Mutation: the part is on side F or B."""
    return _part(ref, side=side)


def package(ref: str, height_mm: float | None = None) -> Mutation:
    """Mutation: the declared package geometry of the part is this high; None: it declares no height."""
    return _part(ref, package=height_mm and dict(height_mm=height_mm, source='mutation'))
