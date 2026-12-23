# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Diagnostic pictures of a candidate board: placement, routed copper, global guides and planner allocations.

These are PNG files for a person or an agent to look at while a board is being placed and routed. They are
drawn from the native candidate, not from KiCad, and each picture says in its header which state it shows
(unplaced, unrouted, routing proposal, or the status of the KiCad check passed in). Pads are drawn
with their real shape, size and hole and tracks with round ends at their real width; zone fill is left out.

    from pcbdc.views import render, render_iteration

    render(candidate, 'out/board.png')                    # all layers, pads coloured by authored module
    render(candidate, 'out/open.png', unresolved=True)    # red lines between parts of a net not yet joined
    render_iteration(candidate, 'out', 3, 'repair')       # one picture per layer plus unresolved and access

    render_global(candidate, guides, 'out/global.png')    # global guides, one picture per routing layer
    render_coordinated(candidate, guides, 'out/plan')     # planner allocation sweeps, four panels per layer
    render_channels(candidate, guides, 'out/plan')        # free channels and the proposals that use them
    render_pressure(layout, measures, 'out/pressure.png') # layout pressure heat map (pcbdc.pressure)

Every function returns a dict with `render_s` and the PNG path(s) written. This is the only module of the
check group that needs Pillow.

Parts
  1. Board views: render, render_iteration, scene
  2. Global guide view: render_global
  3. Planner allocation view: render_coordinated, iteration_guides
  4. Channel view: render_channels
  5. Pressure view: render_pressure
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw

from pcbdc.artifacts import candidate_binding, lean, link_identical
from pcbdc.project import digest, file_digest
from pcbdc.compiler import atomic_write

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.engine import Candidate, Copper

# ---- Part 1: board views ----

LAYER_COLORS = ['#f16b79', '#e3c85a', '#7fd68d', '#6aa9ed']


def render(
    candidate: Candidate,
    path: Path | str,
    *,
    layer: int | None = None,
    checked: Mapping[str, Any] | None = None,
    unresolved: bool = False,
    taps: Iterable[Mapping[str, Any]] | None = None,
    access: bool = False,
    bounds: Sequence[int] | None = None,
) -> Report:
    """Draw the candidate to `path` and save the drawn data beside it as `<stem>.scene.json`.

    layer: index of one copper layer, or None for all. checked: the KiCad check of this exact state; its status
    replaces the header and a check of another state is refused. unresolved: join the separate parts of each
    net by a red line. taps: plane taps to mark in orange. access: mark sampled access proposals and failed
    terminals. bounds: (x1, y1, x2, y2) in nm to zoom in."""
    start = time.perf_counter()
    data = scene(candidate)
    outline = data['outline']['vertices']
    x1, x2 = min(p['x'] for p in outline), max(p['x'] for p in outline)
    y1, y2 = min(p['y'] for p in outline), max(p['y'] for p in outline)
    if bounds is not None:
        x1, y1, x2, y2 = bounds
        if x2 <= x1 or y2 <= y1:
            raise ValueError('Diagnostic viewport must have positive area')
    scale = min(1400 / max(1, x2 - x1), 1000 / max(1, y2 - y1))
    width, height = round((x2 - x1) * scale) + 80, round((y2 - y1) * scale) + 110
    image = Image.new('RGB', (width, height), '#121923')
    draw = ImageDraw.Draw(image)
    xy = lambda p: ((p['x'] - x1) * scale + 40, (p['y'] - y1) * scale + 70)
    draw.polygon([xy(p) for p in outline], fill='#253442', outline='#d2e8f0', width=2)
    for hole in data['cutouts']:
        draw.polygon([xy(p) for p in hole['vertices']], fill='#121923', outline='#d2e8f0')
    _draw_copper(draw, xy, scale, data['copper'], layer)
    design = candidate.database.design
    _draw_pads(draw, xy, scale, data, design, layer)
    if unresolved:
        _draw_unresolved(draw, xy, data, checked)
    if taps:
        _draw_taps(draw, xy, data, taps)
    if access:
        _draw_access(draw, xy, data)
    if data['copper']:
        status = 'NATIVE ROUTING PROPOSAL / UNCHECKED'
    else:
        status = (
            'NATIVE LEGAL PLACEMENT / UNROUTED'
            if candidate.placement_report()['status'] == 'native-legalized'
            else 'UNPLACED / UNROUTED'
        )
    if checked:
        if checked['physical_digest'] != data['report']['physical_digest']:
            raise ValueError('Render check does not describe this native snapshot')
        status = checked['status'].upper()
        data['verification'] = {k: checked[k] for k in ('status', 'board_sha256', 'physical_digest')}
    label = f'{design["name"]} | {status} | {data["report"]["physical_digest"][:12]}'
    if layer is not None:
        label += ' | ' + design['layers'][layer]['name']
    draw.text((20, 20), label, fill='#f0c56c')
    routing = data['report']['routing']
    if routing.get('outcome'):
        draw.text(
            (20, 40),
            f'engine count: {routing["outcome"]}, {routing["unresolved_pads"]} pads unresolved'
            f" (pads joined through a plane count here; KiCad's check decides) | {routing['termination']}",
            fill='#a8b8c8',
        )
    legend = (
        'Orange: sampled access/tap proposals, uncommitted. Red: failed terminals.'
        if access
        else 'Pads by authored module in their real shape; native copper at its real width; zone fill omitted'
    )
    draw.text((20, height - 25), legend, fill='#a8b8c8')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    atomic_write(path.with_suffix('.scene.json'), (json.dumps(data, indent=2) + '\n').encode())
    return dict(render_s=time.perf_counter() - start, png=str(path))


def render_iteration(
    candidate: Candidate,
    directory: Path | str,
    sequence: int,
    suffix: str,
    *,
    checked: Mapping[str, Any] | None = None,
    guides: Mapping[str, Any] | None = None,
) -> Report:
    """The picture set of one stage: every layer, the unresolved connections and the access view.
    Files are named `<board>-<view>-<sequence>-<suffix>.png`."""
    directory = Path(directory)
    name = candidate.database.design['name']
    rows = []
    for layer, definition in enumerate(candidate.database.design['layers']):
        rows.append(
            render(
                candidate,
                directory / f'{name}-routing-{definition["name"]}-{sequence:04d}-{suffix}.png',
                layer=layer,
                checked=checked,
            )
        )
    rows.append(
        render(
            candidate, directory / f'{name}-unresolved-{sequence:04d}-{suffix}.png', checked=checked, unresolved=True
        )
    )
    rows.append(
        render(
            candidate,
            directory / f'{name}-access-{sequence:04d}-{suffix}.png',
            checked=checked,
            taps=(guides or {}).get('plane_taps'),
            access=True,
        )
    )
    if lean():
        link_identical([Path(r['png']).with_suffix('.scene.json') for r in rows])  # every view saves the same scene
    return dict(render_s=sum(r['render_s'] for r in rows), pngs=[r['png'] for r in rows])


def scene(candidate: Candidate) -> Report:
    """Everything `render` draws, as plain data: outline, poses, pad centers, copper and the native report."""
    design = candidate.database.design
    poses = [p.dictionary() for p in candidate.poses()]
    pads = [dict(x=p.x, y=p.y) for p in candidate.pads()]
    return dict(
        version=1,
        report=candidate.report(),
        copper=[c.dictionary() for c in candidate.copper()],
        outline=design['outline'],
        cutouts=design['cutouts'],
        poses=poses,
        pads=pads,
        components=[
            dict(reference=c['reference'], module=c['module'], first_pad=c['first_pad'], pad_count=c['pad_count'])
            for c in design['components']
        ],
    )


def _draw_copper(draw, xy, scale, copper_items, layer):
    """Tracks as lines in their layer's colour with round ends at their real width, vias as light discs with
    their drill."""
    for copper in copper_items:
        if layer is not None and not copper['layers'] & (1 << layer):
            continue
        a = xy(dict(x=copper['x1'], y=copper['y1']))
        b = xy(dict(x=copper['x2'], y=copper['y2']))
        if copper['drill_nm']:
            r = max(2, copper['width_nm'] * scale / 2)
            draw.ellipse((a[0] - r, a[1] - r, a[0] + r, a[1] + r), fill='#d8dfeb', outline='#121923')
            h = copper['drill_nm'] * scale / 2
            if h >= 1:
                draw.ellipse((a[0] - h, a[1] - h, a[0] + h, a[1] + h), fill='#121923')
        else:
            copper_layer = next(i for i in range(32) if copper['layers'] & (1 << i))
            fill = LAYER_COLORS[copper_layer % len(LAYER_COLORS)]
            width = max(1, round(copper['width_nm'] * scale))
            draw.line((a, b), fill=fill, width=width)
            r = width / 2  # a track's ends are round: the disc of its width at each end
            for x, y in (a, b):
                draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)


def _draw_pads(draw, xy, scale, data, design, layer):
    """Pads with their real shape and size on the layer shown, coloured by the module that authored the
    component; a through-hole pad shows its hole. Shapes come from the design's pad rows, orientation from the
    scene's poses: nothing is guessed from names."""
    for ci, component in enumerate(data['components']):
        # Stable functional colors survive iterations, process restarts and runs.
        color = tuple(80 + b % 150 for b in hashlib.sha256(component['module'].encode()).digest()[:3])
        pose = data['poses'][ci]
        for i in range(component['first_pad'], component['first_pad'] + component['pad_count']):
            pad = design['pads'][i]
            if layer is not None and not pad['copper_layers'] & (1 << layer):
                continue
            at = data['pads'][i]
            place = lambda dx, dy, turn=pad['angle_udeg']: _pad_point(pose, pad, at, dx, dy, turn)  # noqa: E731
            offset = pad['copper_offset']
            if pad['kind'] != 'NonPlated':
                size = (pad['size']['x'], pad['size']['y'])
                outline = _pad_outline(pad['shape'], size, pad['roundrect_ratio'], (offset['x'], offset['y']))
                draw.polygon([xy(dict(zip('xy', place(*q)))) for q in outline], fill=color)
            if pad['drill']['x'] and pad['drill']['y']:
                d = pad['drill_offset']
                hole = _pad_outline('Oval', (pad['drill']['x'], pad['drill']['y']), 0.0, (d['x'], d['y']))
                draw.polygon([xy(dict(zip('xy', place(*q)))) for q in hole], fill='#121923', outline='#a8b8c8')


def _pad_point(pose, pad, at, dx, dy, turn_udeg):
    """World position of the point (dx, dy) of a pad's own frame: the pad's angle in the footprint, the mirror of a
    bottom-side part, then the part's angle, counter-clockwise on a page whose y points down. `at` is the pad's
    centre, which the part's pose has already moved and turned."""
    for degrees, flip in ((turn_udeg, False), (pose['angle_udeg'], True)):
        a = math.radians(degrees / 1e6)
        if flip and pose['bottom']:
            dy = -dy  # a bottom-side part is mirrored before it is turned
        dx, dy = dx * math.cos(a) + dy * math.sin(a), -dx * math.sin(a) + dy * math.cos(a)
    return at['x'] + dx, at['y'] + dy


def _pad_outline(shape, size, ratio, offset, arc=6):
    """The outline of a pad in its own frame (nm): a polygon for a rectangle, rounded rectangle, oval (a stadium) or
    circle, around `offset`. A shape drawn from its bounding rectangle is any other: trapezoid, chamfered, custom."""
    w, h = size[0] / 2, size[1] / 2
    ox, oy = offset
    if shape == 'Rect' or shape not in ('RoundRect', 'Oval', 'Circle'):
        return [(ox + sx * w, oy + sy * h) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    r = min(w, h) if shape in ('Oval', 'Circle') else min(w, h) * 2 * ratio
    if shape == 'Circle':
        w = h = r
    points = []
    for cx, cy, start in ((w - r, h - r, 0), (-(w - r), h - r, 90), (-(w - r), -(h - r), 180), (w - r, -(h - r), 270)):
        for k in range(arc + 1):
            a = math.radians(start + 90 * k / arc)
            points.append((ox + cx + r * math.cos(a), oy + cy + r * math.sin(a)))
    return points


def _draw_unresolved(draw, xy, data, checked):
    """A red line from each smaller part of a net to the nearest pad of its largest part."""
    connectivity = checked['connectivity'] if checked else data['report']['routing'].get('connectivity', {})
    groups = {}
    for group in connectivity.get('groups', []):
        groups.setdefault(group['net'], []).append(group['pads'])
    for partitions in groups.values():
        partitions.sort(key=lambda g: (-len(g), g))
        for other in partitions[1:]:
            _, a, b = min(
                (
                    abs(data['pads'][a]['x'] - data['pads'][b]['x']) + abs(data['pads'][a]['y'] - data['pads'][b]['y']),
                    a,
                    b,
                )
                for a in partitions[0]
                for b in other
            )
            draw.line((xy(data['pads'][a]), xy(data['pads'][b])), fill='#ff6565', width=1)


def _draw_taps(draw, xy, data, taps):
    """Plane taps that are not directly on their pad: an orange line from the pad to the tap."""
    for tap in taps:
        if tap['direct']:
            continue
        a = xy(data['pads'][tap['pad']])
        b = xy(dict(x=tap['x'], y=tap['y']))
        draw.line((a, b), fill='#f5b04f', width=1)
        draw.ellipse((b[0] - 3, b[1] - 3, b[0] + 3, b[1] + 3), outline='#f5b04f')


def _draw_access(draw, xy, data):
    """Sampled access proposals in orange and a red ring around each failed terminal."""
    for proposal in data['report']['routing'].get('detailed', {}).get('access_proposals', []):
        points = [xy(p) for p in proposal['preferred']]
        if len(points) > 1:
            draw.line(points, fill='#f5b04f', width=1)
    for failure in data['report']['routing'].get('detailed', {}).get('failures', []):
        at = xy(data['pads'][failure['pad']])
        draw.ellipse((at[0] - 4, at[1] - 4, at[0] + 4, at[1] + 4), outline='#ff6565')


# ---- Part 2: global guide view ----


def render_global(candidate: Candidate, data: Mapping[str, Any], path: Path | str) -> Report:
    """Global guides and unplanned connections, one picture per routing layer; the layer name is inserted
    into the file name of `path`."""
    start = time.perf_counter()
    design = candidate.database.design
    polygon = design['outline']['vertices']
    x0, y0 = min(p['x'] for p in polygon), min(p['y'] for p in polygon)
    x2, y2 = max(p['x'] for p in polygon), max(p['y'] for p in polygon)
    scale = min(1400 / max(1, x2 - x0), 1000 / max(1, y2 - y0))
    size = round((x2 - x0) * scale) + 80, round((y2 - y0) * scale) + 130
    xy = lambda x, y: ((x - x0) * scale + 40, (y - y0) * scale + 80)
    pads = candidate.pad_records()
    paths = []
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for layer, definition in enumerate(design['layers']):
        if not definition['routing']:
            continue
        image = Image.new('RGB', size, '#121923')
        draw = ImageDraw.Draw(image)
        draw.polygon([xy(p['x'], p['y']) for p in polygon], fill='#253442', outline='#d2e8f0', width=2)
        for hole in design['cutouts']:
            draw.polygon([xy(p['x'], p['y']) for p in hole['vertices']], fill='#121923', outline='#d2e8f0')
        for p in pads:
            if p.layers & (1 << layer):
                x, y = xy(p.x, p.y)
                radius = max(2, min(p.size_x, p.size_y) * scale / 2)
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill='#738391')
        for g in data['guides']:
            a, b = xy(g['x1'], g['y1']), xy(g['x2'], g['y2'])
            if g['via']:
                draw.ellipse((a[0] - 2, a[1] - 2, a[0] + 2, a[1] + 2), outline='#eeeeee')
            elif g['layer'] == layer:
                color = tuple(
                    80 + c % 150 for c in hashlib.sha256(design['nets'][g['net']]['name'].encode()).digest()[:3]
                )
                draw.line((a, b), fill='#ff9f40' if g.get('conflict') else color, width=2)
        for c in data['connections']:
            if c['outcome'] != 'planned':
                a, b = pads[c['a']], pads[c['b']]
                draw.line((xy(a.x, a.y), xy(b.x, b.y)), fill='#ff5656', width=1)
        report = data['report']
        draw.text(
            (20, 15),
            f'{design["name"]} | GLOBAL GUIDES ONLY | {definition["name"]} | {report["grid_nm"] / 1e6:g} mm',
            fill='#f0c56c',
        )
        draw.text(
            (20, 38),
            f'{report["termination"]}; unplanned {report["unplanned_connections"]}; coupled conflicts '
            f'{report.get("conflicting_centerline_resources", report.get("conflicting_task_pairs", 0))}',
            fill='#d3dce6',
        )
        draw.text(
            (20, size[1] - 25),
            'Orange: coupled conflicts. Red: unplanned connections. Guides are not checked copper.',
            fill='#a8b8c8',
        )
        prefix, separator, rest = path.stem.partition('-global-')
        stem = (
            prefix + separator + definition['name'] + '-' + rest if separator else path.stem + '-' + definition['name']
        )
        target = path.with_name(stem + path.suffix)
        image.save(target)
        paths.append(str(target))
    return dict(render_s=time.perf_counter() - start, pngs=paths)


# ---- Part 3: planner allocation view ----

PANEL_W, PANEL_H = 780, 620


def render_coordinated(
    candidate: Candidate,
    data: Mapping[str, Any],
    directory: Path | str,
    *,
    region: Sequence[int] | None = None,
    copper: Iterable[Copper] | None = None,
    final_only: bool = False,
) -> Report:
    """One four-panel picture per planner sweep and layer: estimated use, lane capacity, selected proposals and
    congestion history. Every sweep is drawn, also rejected and partial ones, unless final_only is set.
    region: (x1, y1, x2, y2) in nm to zoom in. copper: native copper items to overlay on the last panel.
    Also writes `render.json` with the identities of what was drawn."""
    start = time.perf_counter()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    design = candidate.database.design
    if data['report']['pose_digest'] != candidate.report()['pose_digest']:
        raise ValueError('Allocation view has a different placement identity')
    records = data['coordination']
    maps = records['maps']
    view = SimpleNamespace(design=design, maps=maps, tasks=records['tasks'], copper=copper)
    view.nx, view.ny, view.pitch = maps['nx'], maps['ny'], maps['bin_nm']
    view.cells = view.nx * view.ny
    view.polygon = design['outline']['vertices']
    view.x0, view.y0, view.x2, view.y2 = region or (
        min(p['x'] for p in view.polygon),
        min(p['y'] for p in view.polygon),
        max(p['x'] for p in view.polygon),
        max(p['y'] for p in view.polygon),
    )
    view.scale = min((PANEL_W - 50) / max(1, view.x2 - view.x0), (PANEL_H - 75) / max(1, view.y2 - view.y0))
    view.pads = candidate.pad_records()
    paths = []
    sweeps = records['iterations'][-1:] if final_only else records['iterations']
    for sweep in sweeps:
        # Not drawn from; rebuilding the sweep's proposals rejects a selection that does not fit the tasks.
        iteration_guides(data, sweep['iteration'])
        marks = SimpleNamespace(
            selected=sweep['selection'],
            contested={task for pair in sweep['conflicts'] for task in pair},
            history=dict(sweep['spatial_history']),
        )
        for li, layer in enumerate(maps['layers']):
            image = _allocation_picture(view, marks, data['report'], sweep, li, layer)
            target = (
                directory
                / f'{design["name"]}-allocation-{sweep["iteration"]:04d}-{design["layers"][layer]["name"]}.png'
            )
            image.save(target)
            paths.append(str(target))
    result = dict(
        render_s=time.perf_counter() - start,
        pngs=paths,
        rendered_iterations=[s['iteration'] for s in sweeps],
        allocation_sha256=digest(data),
        binding=candidate_binding(candidate),
        physical_digest=candidate.report()['physical_digest'],
        renderer_sha256=file_digest(Path(__file__)),
        actual_copper_supplied=copper is not None,
        png_sha256={str(Path(p).name): file_digest(p) for p in paths},
    )
    (directory / 'render.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def iteration_guides(data: Mapping[str, Any], iteration: int) -> Report:
    """Reconstruct proposal geometry; this function never creates copper."""
    records = data['coordination']
    sweep = next(s for s in records['iterations'] if s['iteration'] == iteration)
    conflicting = {task for pair in sweep['conflicts'] for task in pair}
    guides = []
    for task, choice in zip(records['tasks'], sweep['selection']):
        if choice < 0:
            continue
        alternative = task['alternatives'][choice]
        for path in alternative['paths']:
            for a, b in zip(path['points'], path['points'][1:]):
                guides.append(
                    dict(
                        net=path['net'],
                        layer=a[2],
                        x1=a[0],
                        y1=a[1],
                        x2=b[0],
                        y2=b[1],
                        via=a[2] != b[2],
                        conflict=task['id'] in conflicting,
                    )
                )
    return dict(
        major=1,
        report=dict(data['report'], active_iteration=iteration),
        guides=guides,
        plane_taps=data['plane_taps'],
        connections=[],
    )


def color(net: object) -> tuple[int, ...]:
    """A stable colour per net or task id."""
    return tuple(85 + v % 165 for v in hashlib.sha256(str(net).encode()).digest()[:3])


def _allocation_picture(view, marks, report, sweep, li, layer):
    """The four panels of one sweep on one layer under a common header line."""
    design, maps = view.design, view.maps
    image = Image.new('RGB', (PANEL_W * 2, PANEL_H * 2 + 55), '#111821')
    draw = ImageDraw.Draw(image)
    draw.text(
        (20, 12),
        f'{design["name"]} | {design["layers"][layer]["name"]} | {report["grid_nm"] / 1e6:g} mm | '
        f'sweep {sweep["iteration"]} | seed {report["seed"]} | '
        f'conflicting task pairs {sweep["conflicting_task_pairs"]} | missing branches {sweep["missing_branches"]}',
        fill='#f0d59a',
    )
    titles = [
        'RUDY estimated footprint fraction: dark 0 / orange >=60% (unvalidated)',
        'Bin-crossing lanes: H blue / V green, 0-8; width/clear '
        f'{maps["width_classes"][0][0] / 1e6:g}/{maps["width_classes"][0][1] / 1e6:g} mm',
        'Selected proposals: bundles coloured; conflicts outlined orange',
        'Spatial congestion history; detailed copper cyan when supplied',
    ]
    for panel, title in enumerate(titles):
        ox, oy = (panel % 2) * PANEL_W, 40 + (panel // 2) * PANEL_H
        image.paste(_allocation_panel(view, marks, li, layer, panel, title), (ox, oy))
    return image


def _allocation_panel(view, marks, li, layer, panel, title):
    """One panel on its own canvas, so that a zoomed view cannot spill into its neighbours.
    panel: 0 estimated use, 1 lane capacity, 2 selected proposals, 3 congestion history with copper."""
    design = view.design
    clip = Image.new('RGB', (PANEL_W, PANEL_H), '#111821')
    local = ImageDraw.Draw(clip)

    def pt(x, y):
        return (25 + (x - view.x0) * view.scale, 45 + (y - view.y0) * view.scale)

    local.text((15, 10), title, fill='#dce6ef')
    local.polygon([pt(p['x'], p['y']) for p in view.polygon], fill='#202e3a', outline='#a1b2bf', width=1)
    for hole in design['cutouts']:
        local.polygon([pt(p['x'], p['y']) for p in hole['vertices']], fill='#111821', outline='#a1b2bf')
    _shade_bins(local, pt, view, marks.history, li, panel)
    if panel >= 2:
        _draw_selected_proposals(local, pt, view, marks, layer)
        if panel == 3 and view.copper is not None:
            for c in view.copper:
                if not c.drill_nm and c.layers & (1 << layer):
                    local.line((pt(c.x1, c.y1), pt(c.x2, c.y2)), fill='#42f4e7', width=2)
    for p in view.pads:
        if p.layers & (1 << layer):
            a = pt(p.x, p.y)
            local.ellipse((a[0] - 1.5, a[1] - 1.5, a[0] + 1.5, a[1] + 1.5), fill='#c2c9cc')
    # A zoomed board polygon can cover the title area; redraw its
    # opaque header last so every panel remains identifiable.
    local.rectangle((0, 0, PANEL_W, 39), fill='#111821')
    local.text((15, 10), title, fill='#dce6ef')
    if panel >= 2:
        label = ' | '.join(t['name'] for t in view.tasks if t['bundle'])
        local.text((15, 25), label, fill='#a8cacc')
    return clip


def _shade_bins(local, pt, view, history, li, panel):
    """Colour the planner's grid bins of one layer by the quantity this panel shows."""
    maps, nx, pitch = view.maps, view.nx, view.pitch
    for y in range(view.ny):
        for x in range(nx):
            index = li * view.cells + y * nx + x
            left, top = maps['x0'] + x * pitch, maps['y0'] + y * pitch
            if left > view.x2 or left + pitch < view.x0 or top > view.y2 or top + pitch < view.y0:
                continue
            a, b = pt(left, top), pt(left + pitch, top + pitch)
            if panel == 0:
                v = (maps['rudy_h_nm2'][index] + maps['rudy_v_nm2'][index]) / pitch**2
                t = min(1, v / 0.6)
                local.rectangle((a, b), fill=(int(25 + 210 * t), int(40 + 60 * t), int(55 - 20 * t)))
            elif panel == 1:
                h, v = maps['capacity_h'][index], maps['capacity_v'][index]
                local.rectangle((a, b), fill=(25, int(30 + min(v, 8) * 22), int(30 + min(h, 8) * 22)))
            elif panel == 3 and history.get(index):
                t = min(1, history[index] / 4)
                local.rectangle((a, b), fill=(int(60 + 180 * t), 30, int(55 + 100 * t)))


def _draw_selected_proposals(local, pt, view, marks, layer):
    """The selected alternative of every task: bundles in their own colour, contested ones outlined orange."""
    for task, choice in sorted(zip(view.tasks, marks.selected), key=lambda pair: pair[0]['bundle']):
        if choice < 0:
            continue
        alternative = task['alternatives'][choice]
        tint = color(task['id']) if task['bundle'] else ('#d58c47' if task['id'] in marks.contested else '#627583')
        for path in alternative['paths']:
            for a, b in zip(path['points'], path['points'][1:]):
                if a[2] == b[2] == layer:
                    if task['bundle'] and task['id'] in marks.contested:
                        local.line((pt(*a[:2]), pt(*b[:2])), fill='#ff9e48', width=5)
                    local.line((pt(*a[:2]), pt(*b[:2])), fill=tint, width=3 if task['bundle'] else 1)
                elif a[2] != b[2]:
                    at = pt(*a[:2])
                    radius = 2.5
                    local.ellipse((at[0] - radius, at[1] - radius, at[0] + radius, at[1] + radius), outline=tint)


# ---- Part 4: channel view ----


def render_channels(
    candidate: Candidate,
    data: Mapping[str, Any],
    directory: Path | str,
    *,
    region: Sequence[int] | None = None,
    copper: Iterable[Copper] | None = None,
) -> Report:
    """Free-space regions, potential boundary gates, and selected route geometry: one picture per layer.
    Also writes `channels-render.json` with the identities of what was drawn."""
    start = time.perf_counter()
    if data['report']['pose_digest'] != candidate.report()['pose_digest']:
        raise ValueError('Channel view has a different placement identity')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    model = data['coordination']['channels']
    maps = data['coordination']['maps']
    design = candidate.database.design
    outline = design['outline']['vertices']
    bounds = region or (
        min(p['x'] for p in outline),
        min(p['y'] for p in outline),
        max(p['x'] for p in outline),
        max(p['y'] for p in outline),
    )
    x0, y0, x2, y2 = bounds
    scale = min(1300 / max(1, x2 - x0), 950 / max(1, y2 - y0))
    size = (round((x2 - x0) * scale) + 70, round((y2 - y0) * scale) + 120)
    point = lambda x, y: (35 + (x - x0) * scale, 80 + (y - y0) * scale)
    pitch = model['fine_pitch_nm']
    paths = []
    for li, layer in enumerate(maps['layers']):
        image = Image.new('RGB', size, '#101923')
        draw = ImageDraw.Draw(image)
        draw.polygon([point(p['x'], p['y']) for p in outline], fill='#202e3a', outline='#a6bdc9')
        _draw_free_regions(draw, point, model, pitch, li)
        _draw_channel_proposals(draw, point, data['coordination']['tasks'], layer)
        if copper is not None:
            for c in copper:
                if c.layers & (1 << layer):
                    if c.drill_nm:
                        x, y = point(c.x1, c.y1)
                        draw.ellipse((x - 2, y - 2, x + 2, y + 2), outline='#64efed')
                    else:
                        draw.line((point(c.x1, c.y1), point(c.x2, c.y2)), fill='#64efed', width=2)
        draw.rectangle((0, 0, size[0], 65), fill='#101923')
        draw.text(
            (15, 12),
            f'{design["name"]} | {design["layers"][layer]["name"]} | connected interval resources | '
            f'{data["report"]["grid_nm"] / 1e6:g} mm',
            fill='#efdaa4',
        )
        draw.text(
            (15, 32),
            'Green: potential boundary gates. Search checks vertical/via legality. Coloured: channel proposals.',
            fill='#c5d2d9',
        )
        draw.text(
            (15, 48),
            'Cyan: exact native copper when supplied. Regions are coordinate choices, not independent tracks.',
            fill='#a6c5d1',
        )
        target = directory / f'{design["name"]}-channels-{design["layers"][layer]["name"]}.png'
        image.save(target)
        paths.append(str(target))
    result = dict(
        render_s=time.perf_counter() - start,
        pngs=paths,
        allocation_sha256=digest(data),
        physical_digest=candidate.report()['physical_digest'],
        binding=candidate_binding(candidate),
        renderer_sha256=file_digest(Path(__file__)),
        actual_copper_supplied=copper is not None,
        png_sha256={Path(p).name: file_digest(p) for p in paths},
    )
    (directory / 'channels-render.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def _draw_free_regions(draw, point, model, pitch, li):
    """Shade the free regions of one layer (first width class) and mark in green where a region meets the
    one in the row above: a potential boundary gate."""
    starts, ends = {}, {}
    for wc, l, lo, hi, y1, y2 in model['regions']:
        if wc or l != li:
            continue
        a = point(model['x0'] + lo * pitch, model['y0'] + y1 * pitch)
        b = point(model['x0'] + hi * pitch, model['y0'] + y2 * pitch)
        shade = (30 + (lo + y1) % 25, 55 + (hi + y2) % 30, 65 + (lo + hi) % 35)
        draw.rectangle((a, b), fill=shade, outline='#577078', width=1)
        starts.setdefault(y1, []).append((lo, hi))
        ends.setdefault(y2, []).append((lo, hi))
    for y, below in starts.items():
        above = ends.get(y - 1, [])
        a = b = 0
        above.sort()
        below.sort()
        while a < len(above) and b < len(below):
            lo = max(above[a][0], below[b][0])
            hi = min(above[a][1], below[b][1])
            if lo <= hi:
                yy = model['y0'] + (y - 0.5) * pitch
                draw.line(
                    (point(model['x0'] + lo * pitch, yy), point(model['x0'] + hi * pitch, yy)),
                    fill='#61b087',
                    width=1,
                )
            if above[a][1] < below[b][1]:
                a += 1
            else:
                b += 1


def _draw_channel_proposals(draw, point, tasks, layer):
    """The selected channel alternative of every task, coloured by net; layer changes as yellow rings."""
    for task in tasks:
        if task['selected'] < 0:
            continue
        alternative = task['alternatives'][task['selected']]
        if not alternative['pattern'].startswith('channel'):
            continue
        for path in alternative['paths']:
            tint = color(path['net'])
            for a, b in zip(path['points'], path['points'][1:]):
                if a[2] == b[2] == layer:
                    draw.line((point(*a[:2]), point(*b[:2])), fill=tint, width=3)
                elif a[2] != b[2]:
                    x, y = point(*a[:2])
                    draw.ellipse((x - 3, y - 3, x + 3, y + 3), outline='#f5df96')


# ---- Part 5: pressure view ----

PRESSURE_SCALE = ['#1d2b3a', '#2f4f5f', '#3f7a6a', '#8fa645', '#e0b23a', '#e66d3a', '#d8324f']


def render_pressure(
    layout: Any, measures: Mapping[str, Any], path: Path | str, *, key: str = 'fill', grid: int = -1,
    opens: Iterable[Sequence[float]] = (),
) -> Report:  # fmt: skip
    """A heat map of one layout measure (pcbdc.pressure): the cells of a grid (default the finest) shaded by
    `key` with its value printed, every courtyard as an outline, package sides with blocked pads in orange, and
    the given open positions (mm) as red crosses. Drawn from a pcbdc.pressure.Layout, so it also works for runs
    read back from their records."""
    start = time.perf_counter()
    g = measures['grids'][grid]
    x1, y1, x2, y2 = layout.board
    scale = min(1400 / max(1e-6, x2 - x1), 1000 / max(1e-6, y2 - y1))
    width, height = round((x2 - x1) * scale) + 80, round((y2 - y1) * scale) + 110
    image = Image.new('RGB', (width, height), '#121923')
    draw = ImageDraw.Draw(image)
    xy = lambda x, y: ((x - x1) * scale + 40, (y - y1) * scale + 70)
    top = max([c[key] for c in g['cells']] + [1e-9])
    for c in g['cells']:
        bx = c['box']
        shade = PRESSURE_SCALE[min(len(PRESSURE_SCALE) - 1, int(len(PRESSURE_SCALE) * c[key] / top))]
        draw.rectangle([xy(bx[0], bx[1]), xy(bx[2], bx[3])], fill=shade, outline='#4a5a6a')
        value = round(100 * c[key]) if key in ('fill', 'demand', 'free') else c[key]
        draw.text((xy(bx[0], bx[1])[0] + 6, xy(bx[0], bx[1])[1] + 6), f'{value}' + (f' / {c["opens"]} opens'
                  if c.get('opens') else ''), fill='#f4f4f4')  # fmt: skip
    for b in layout.bodies:
        draw.rectangle([xy(b[0], b[1]), xy(b[2], b[3])], outline='#c8d4dc')
    blocked = {(row['part'], p) for row in measures.get('sides', []) for p in row.get('blocked_pads', [])}
    for i, (px, py) in enumerate(layout.pads):
        if any(layout.pad_name(i) == p for _, p in blocked):
            cx, cy = xy(px, py)
            draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill='#ff9d3a')
    for x, y in opens:
        cx, cy = xy(x, y)
        draw.line([cx - 7, cy - 7, cx + 7, cy + 7], fill='#ff3b4e', width=3)
        draw.line([cx - 7, cy + 7, cx + 7, cy - 7], fill='#ff3b4e', width=3)
    words = dict(fill='courtyard fill %', pads='pads per cm2', demand='routing demand %', free='free area %')
    draw.text((20, 20), f'{layout.design["name"]} | layout pressure: {words.get(key, key)}, grid {g["columns"]} x '
              f'{g["rows"]}', fill='#f0c56c')  # fmt: skip
    draw.text((20, height - 25), 'Orange: pads facing a part that is not a cell member. Red: opens of the KiCad check.',
              fill='#a8b8c8')  # fmt: skip
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return dict(render_s=time.perf_counter() - start, png=str(path))
