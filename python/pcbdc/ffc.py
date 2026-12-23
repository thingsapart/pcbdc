# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Cable entry of flat-cable connectors: does each connector's cable mouth open toward a board edge?

`entries(candidate)` audits every placed part of the one footprint family it knows, a 30-contact 0.5 mm
flat-cable connector with two mounting lands (footprint name containing AFC42_30_VERIFIED_LANDS): the
outward direction comes from the placed numbered and mounting lands, not from an angle convention, and the
connector passes when the board edge lies within the corridor depth in front of its mouth. A board without
such parts has nothing to audit. The run's cable-entry stage (recipe option ffc_entry) fails a placement
that does not pass; `render_entries` draws the corridors. Read-only: a review diagnostic, not a router score.

Parts
  1. entries: the audit
  2. render_entries: a picture of the corridors
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

from pcbdc.stages import save

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.engine import Candidate

# ---- Part 1: the audit ----


def entries(candidate: Candidate, depth_nm: int = 7_000_000) -> list[Report]:
    design = candidate.database.design
    points = candidate.pads()
    outline = [(p['x'], p['y']) for p in design['outline']['vertices']]

    def cross(a, b):
        return a[0] * b[1] - a[1] * b[0]

    def inside(p):
        result = False
        for a, b in zip(outline, outline[1:] + outline[:1]):
            if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < (b[0] - a[0]) * (p[1] - a[1]) / (b[1] - a[1]) + a[0]:
                result = not result
        return result

    result = []
    for i, part in enumerate(design['components']):
        if 'AFC42_30_VERIFIED_LANDS' not in part['footprint']:
            continue
        pads = {
            design['pads'][p]['number']: (points[p].x, points[p].y)
            for p in range(part['first_pad'], part['first_pad'] + part['pad_count'])
        }
        if not all(str(p) in pads for p in range(1, 31)) or not all(p in pads for p in ('MP1', 'MP2')):
            raise ValueError('Incomplete AFC42 land inventory')
        origin = tuple(sum(pads[str(p)][axis] for p in range(1, 31)) / 30 for axis in (0, 1))
        mount = tuple((pads['MP1'][axis] + pads['MP2'][axis]) / 2 for axis in (0, 1))
        direction = tuple((mount[axis] - origin[axis]) / 2_500_000 for axis in (0, 1))
        if abs(math.hypot(*direction) - 1) > 1e-8:
            raise ValueError('Unrecognized AFC42 mounting geometry')
        xaxis = tuple((pads['30'][axis] - pads['1'][axis]) / 14_500_000 for axis in (0, 1))
        mouth = tuple(origin[axis] + 3_500_000 * direction[axis] for axis in (0, 1))
        hits = []
        for a, b in zip(outline, outline[1:] + outline[:1]):
            edge = (b[0] - a[0], b[1] - a[1])
            den = cross(direction, edge)
            if abs(den) < 1e-12:
                continue
            delta = (a[0] - mouth[0], a[1] - mouth[1])
            t = cross(delta, edge) / den
            u = cross(delta, direction) / den
            if (
                t >= -2
                and -1e-9 <= u <= 1 + 1e-9
                and not inside(tuple(mouth[axis] + (max(0, t) + 10) * direction[axis] for axis in (0, 1)))
            ):
                hits.append(max(0, t))
        exit_nm = min(hits) if hits else None
        transform = lambda p: [round(origin[axis] + p['x'] * xaxis[axis] + p['y'] * direction[axis]) for axis in (0, 1)]
        result.append(
            dict(
                reference=part['reference'],
                pose=candidate.poses()[i].dictionary(),
                footprint=part['footprint'],
                pad_row_nm=origin,
                pin1_nm=pads['1'],
                mouth_nm=mouth,
                outward_axis=direction,
                board_exit_distance_nm=exit_nm,
                corridor_depth_nm=depth_nm,
                edge_entry=exit_nm is not None and exit_nm <= depth_nm,
                courtyard_nm=[[transform(p) for p in poly['vertices']] for poly in part['courtyard']],
                corridor_nm=[
                    transform(dict(x=x, y=y))
                    for x, y in [
                        (-9_000_000, 3_500_000),
                        (9_000_000, 3_500_000),
                        (9_000_000, 3_500_000 + depth_nm),
                        (-9_000_000, 3_500_000 + depth_nm),
                    ]
                ],
            )
        )
    return result


# ---- Part 2: a picture of the corridors ----


def render_entries(candidate: Candidate, path: Path | str, *, label: str) -> Report:
    rows = entries(candidate)
    outline = candidate.database.design['outline']['vertices']
    margin = 9_000_000
    x1 = min(p['x'] for p in outline) - margin
    x2 = max(p['x'] for p in outline) + margin
    y1 = min(p['y'] for p in outline) - margin
    y2 = max(p['y'] for p in outline) + margin
    scale = min(1200 / (x2 - x1), 900 / (y2 - y1))
    size = (round((x2 - x1) * scale) + 60, round((y2 - y1) * scale) + 100)
    image = Image.new('RGB', size, '#121923')
    draw = ImageDraw.Draw(image)
    xy = lambda p: (30 + (p[0] - x1) * scale, 65 + (p[1] - y1) * scale)
    draw.polygon([xy((p['x'], p['y'])) for p in outline], fill='#253442', outline='#d2e8f0', width=2)
    draw.text((20, 16), candidate.database.design['name'] + ' | FFC CABLE ENTRY | ' + label, fill='#f0c56c')
    for row in rows:
        color = '#7fd68d' if row['edge_entry'] else '#ff6565'
        draw.polygon([xy(p) for p in row['corridor_nm']], outline=color, width=2)
        for poly in row['courtyard_nm']:
            draw.polygon([xy(p) for p in poly], fill='#71588a', outline='#d6b7ef', width=2)
        a = xy(row['mouth_nm'])
        b = xy([row['mouth_nm'][i] + 6_000_000 * row['outward_axis'][i] for i in (0, 1)])
        draw.line([a, b], fill=color, width=4)
        dx, dy = b[0] - a[0], b[1] - a[1]
        norm = math.hypot(dx, dy)
        ux, uy = dx / norm, dy / norm
        draw.polygon(
            [b, (b[0] - 12 * ux + 6 * uy, b[1] - 12 * uy - 6 * ux), (b[0] - 12 * ux - 6 * uy, b[1] - 12 * uy + 6 * ux)],
            fill=color,
        )
        pin = xy(row['pin1_nm'])
        draw.rectangle([pin[0] - 3, pin[1] - 3, pin[0] + 3, pin[1] + 3], fill='#ffe082')
        origin = xy(row['pad_row_nm'])
        distance = row['board_exit_distance_nm']
        text = 'none' if distance is None else f'{distance / 1e6:g} mm'
        draw.text((origin[0] + 6, origin[1] - 20), row['reference'] + ' | exit ' + text, fill=color)
    draw.text(
        (20, size[1] - 23),
        'Arrow: cable leaves mouth. Purple: footprint courtyard. Yellow: pin 1. Routing not shown.',
        fill='#a8b8c8',
    )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    record = dict(png=str(path), physical_digest=candidate.report()['physical_digest'], label=label, connectors=rows)
    save(path.with_suffix('.json'), record)
    return record
