# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Last resort: a KiCad footprint converted from EasyEDA's library, for your own designs only.

    pcbdc parts easyeda C2765186 --personal-use                 # into <project assets>/footprints/EasyEDA_personal/
    pcbdc parts easyeda C2765186 C431540 --personal-use --output /tmp/fp

Prefer, in this order: a footprint the project already has, a KiCad standard library footprint (`pcbdc parts pick`
shows which parts have one), a footprint drawn from the datasheet's land pattern. Use this only when none of those
is practical.

Terms. The footprint data belongs to JLCEDA/EasyEDA. EasyEDA's terms allow personal and internal use of its services
and forbid copying, redistributing or making derivative works of its content, and bulk or systematic automated
downloading; each record also carries a licence notice that requires any tool reproducing it to state prominently
that it comes from the "JLCEDA/EasyEDA Official Library", with links to https://lceda.cn/ and https://easyeda.com,
and not to remove that notice. So this command:

  * fetches one record per part you name (cached; the same request `pcbdc parts orient` makes), never in bulk;
  * writes the source statement and the record's own licence text into the footprint (properties and a visible
    F.Fab text) and into a <name>.source.json beside it, and a README.md in the folder;
  * refuses to run without --personal-use.

Keep these files out of anything you publish or share (a public repository, a library, a design you distribute as
source). Fabrication outputs of your own board are the normal use; whether even that suits your case is yours to
judge, not this tool's.

What is converted: pads (rectangle, oval, circle, polygon as a custom pad; SMD on either side, plated and
non-plated holes, slots), holes, silkscreen and documentation lines, circles, arcs, rectangles and polygons. A
courtyard is drawn 0.25 mm around the pads and the body outline. Not converted: copper regions outside pads (noted:
check an exposed pad), board-outline shapes, text and the 3D model. Each import prints what it left out.

EasyEDA's drawing is not the manufacturer's: compare pads, pin 1 and polarity with the datasheet before relying on
it.

Parts
  1. Terms and the import command: TERMS, import_footprint
  2. The conversion: convert and its shape helpers
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

UNIT = 0.254  # EasyEDA document units are 10 mil
LIBRARY = 'EasyEDA_personal'
SOURCE = 'JLCEDA/EasyEDA Official Library (https://lceda.cn/, https://easyeda.com)'
TERMS = (
    'EasyEDA footprints belong to JLCEDA/EasyEDA. Their terms allow personal and internal use and forbid '
    'redistribution, derivative works and bulk downloading; each record requires the source to be stated as the '
    '"JLCEDA/EasyEDA Official Library" with links to https://lceda.cn/ and https://easyeda.com. '
    'Converted footprints are for your own designs: keep them out of anything you publish or share.'
)
README = f"""# EasyEDA footprints: personal use only

The footprints in this folder were converted by `pcbdc parts easyeda` from the {SOURCE}.

{TERMS}

Each `<name>.kicad_mod` carries the source and the record's own licence text; `<name>.source.json` records the LCSC
code, the record's update time and digest and the licence text. Do not remove these notices, and do not commit this
folder to a public repository or publish it in a library. Prefer a KiCad standard footprint or one drawn from the
datasheet; compare these pads with the datasheet before relying on them.
"""


# ---- Part 1: the import command ----


def default_folder() -> Path:
    """<project assets>/footprints/EasyEDA_personal, or ./footprints/EasyEDA_personal outside a project."""
    try:
        from pcbdc.project import Project

        project = Project.open()
    except (ValueError, OSError):  # outside a project
        project = None
    base = Path(project.assets) if project is not None else Path.cwd()
    return base / 'footprints' / LIBRARY


def import_footprint(
    code: str, folder: Path | str | None = None, *, refresh: bool = False, record: Mapping[str, Any] | None = None
) -> tuple[Path, list[str]]:
    """Fetch (or reuse the cached) EasyEDA record of one LCSC part, convert it and write <folder>/<name>.kicad_mod
    with its .source.json; returns (path, notes about what was not converted)."""
    from pcbdc import orient

    code = code.strip().upper()
    if not re.fullmatch(r'C\d+', code):
        raise ValueError(f'{code}: expected an LCSC code such as C2765186')
    if record is None:
        record = orient.fetch_house(code, refresh=refresh)
    if not record or not record.get('packageDetail'):
        raise ValueError(f'{code}: EasyEDA has no footprint for this part')
    folder = Path(folder) if folder else default_folder()
    folder.mkdir(parents=True, exist_ok=True)
    readme = folder / 'README.md'
    if not readme.exists():
        readme.write_text(README)
    title = record['packageDetail'].get('title') or code
    name = re.sub(r'[^A-Za-z0-9_.+-]+', '_', f'{title}_{code}').strip('_')
    text, notes = convert(record, name, code)
    path = folder / f'{name}.kicad_mod'
    path.write_text(text)
    head = record['packageDetail']['dataStr'].get('head', {})
    (folder / f'{name}.source.json').write_text(
        json.dumps(
            dict(
                lcsc=code,
                footprint=f'{LIBRARY}:{name}' if folder.name == LIBRARY else name,
                part=record.get('title'),
                package=title,
                source=SOURCE,
                use='personal use only: do not publish or redistribute',
                record_updated=record.get('updated_at') or record.get('updateTime'),
                record_sha256=hashlib.sha256(json.dumps(record['packageDetail'], sort_keys=True).encode()).hexdigest(),
                converted=time.strftime('%Y-%m-%d'),
                notes=notes,
                licence=head.get('c_para', {}).get('license', ''),
            ),
            indent=1,
            ensure_ascii=False,
        )
    )
    return path, notes


# ---- Part 2: the conversion ----

LAYERS = {'3': 'F.SilkS', '4': 'B.SilkS', '12': 'F.Fab', '13': 'F.Fab', '99': 'F.Fab', '100': 'F.Fab', '101': 'F.Fab'}
SKIPPED = {
    '1': 'top copper',
    '2': 'bottom copper',
    '5': 'top paste',
    '6': 'bottom paste',
    '7': 'top solder mask',
    '8': 'bottom solder mask',
    '10': 'board outline',
    '11': 'multilayer copper',
}


def _q(s: str) -> str:
    return '"' + str(s).replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ') + '"'


def _f(x: float) -> str:
    return f'{x:.4f}'.rstrip('0').rstrip('.') if abs(x) > 5e-5 else '0'


class _Frame:
    """Document units about the footprint origin -> millimetres (y stays down, as in KiCad)."""

    def __init__(self, head: Mapping[str, Any]):
        self.ox, self.oy = float(head.get('x', 0)), float(head.get('y', 0))

    def __call__(self, x: Any, y: Any) -> tuple[float, float]:
        return (float(x) - self.ox) * UNIT, (float(y) - self.oy) * UNIT


def _points(text: str) -> list[tuple[float, float]]:
    v = [float(t) for t in re.split(r'[\s,]+', text.strip()) if t]
    return list(zip(v[0::2], v[1::2]))


def _path_points(path: str) -> list[tuple[float, float]] | None:
    """Vertices of an SVG path made of M/L/Z only, else None."""
    if re.search(r'[AaCcQqSsTtHhVv]', path):
        return None
    return _points(re.sub(r'[MLZmlz]', ' ', path))


def _arc(path: str) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None:
    """(start, mid, end) of an SVG 'M x y A rx ry rot large sweep x y' arc of a circle, in document units."""
    m = re.match(
        r'\s*M\s*([-\d.]+)[\s,]+([-\d.]+)\s*A\s*([-\d.]+)[\s,]+([-\d.]+)[\s,]+([-\d.]+)[\s,]+([01])[\s,]+([01])'
        r'[\s,]+([-\d.]+)[\s,]+([-\d.]+)',
        path,
    )
    if not m:
        return None
    x1, y1, rx, _ry, _rot, large, sweep, x2, y2 = (float(m[i]) for i in range(1, 10))
    dx, dy = (x2 - x1) / 2, (y2 - y1) / 2
    d = math.hypot(dx, dy)
    if d == 0 or rx == 0:
        return None
    r = max(rx, d)
    h = math.sqrt(max(r * r - d * d, 0))
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    ux, uy = -dy / d, dx / d
    sign = 1 if large != sweep else -1
    cx, cy = mx + sign * h * ux, my + sign * h * uy
    a1, a2 = math.atan2(y1 - cy, x1 - cx), math.atan2(y2 - cy, x2 - cx)
    delta = a2 - a1
    if sweep:  # positive angle direction in y-down coordinates
        delta = delta if delta > 0 else delta + 2 * math.pi
    else:
        delta = delta if delta < 0 else delta - 2 * math.pi
    am = a1 + delta / 2
    return (x1, y1), (cx + r * math.cos(am), cy + r * math.sin(am)), (x2, y2)


def _simplify(points: Sequence[tuple[float, float]], tol: float = 0.005) -> list[tuple[float, float]]:
    """The polygon without repeated and collinear vertices (EasyEDA often draws a rectangle with doubled corners)."""
    pts: list[tuple[float, float]] = []
    for p in points:
        if not pts or math.dist(p, pts[-1]) > tol:
            pts.append(p)
    if len(pts) > 1 and math.dist(pts[0], pts[-1]) <= tol:
        pts.pop()
    changed = True
    while changed and len(pts) > 3:
        changed = False
        for i in range(len(pts)):
            a, b, c = pts[i - 1], pts[i], pts[(i + 1) % len(pts)]
            cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
            if abs(cross) <= tol * max(math.dist(a, c), tol):
                pts.pop(i)
                changed = True
                break
    return pts


def _rect_pad(points: Sequence[tuple[float, float]]) -> tuple[float, float, float] | None:
    """(width, height, KiCad angle) of a pad given as its corners in mm, y down; None if it is not a rectangle.
    Angles within 0.1 degree of a quarter turn are snapped to it."""
    points = _simplify(points)
    if len(points) != 4:
        return None
    (ax, ay), (bx, by), (cx, cy), _ = points
    e1, e2 = (bx - ax, by - ay), (cx - bx, cy - by)
    if abs(e1[0] * e2[0] + e1[1] * e2[1]) > 1e-2 * (math.hypot(*e1) * math.hypot(*e2) + 1e-9):
        return None
    w, h = math.hypot(*e1), math.hypot(*e2)
    angle = math.degrees(math.atan2(-e1[1], e1[0])) % 180  # KiCad angles turn counterclockwise on screen
    quarter = round(angle / 90) * 90
    if abs(angle - quarter) < 0.1:
        angle = quarter % 180
    if angle == 90:
        w, h, angle = h, w, 0.0
    return w, h, angle if angle <= 90 else angle - 180


def convert(record: Mapping[str, Any], name: str, code: str = '') -> tuple[str, list[str]]:
    """(.kicad_mod text, notes) of an EasyEDA component record's footprint."""
    data = record['packageDetail']['dataStr']
    head = data.get('head', {})
    at = _Frame(head)
    licence = head.get('c_para', {}).get('license', '')
    pads: list[str] = []
    graphics: list[str] = []
    notes: list[str] = []
    extent: list[tuple[float, float]] = []
    tht = False

    def line(a, b, layer, width):
        graphics.append(
            f'  (fp_line (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
            f'(stroke (width {_f(width)}) (type solid)) (layer {_q(layer)}))'
        )

    skipped: dict[str, int] = {}
    for shape in data.get('shape', []):
        f = shape.split('~')
        kind = f[0]
        if kind == 'PAD':
            pad, is_tht, corners = _pad(f, at, notes)
            if pad:
                pads.append(pad)
                extent += corners
                tht |= is_tht
        elif kind == 'HOLE':
            (x, y), d = at(f[1], f[2]), 2 * float(f[3]) * UNIT
            pads.append(
                f'  (pad "" np_thru_hole circle (at {_f(x)} {_f(y)}) (size {_f(d)} {_f(d)}) (drill {_f(d)}) '
                f'(layers "*.Cu" "*.Mask"))'
            )
            extent += [(x - d / 2, y - d / 2), (x + d / 2, y + d / 2)]
            tht = True
        elif kind in ('TRACK', 'CIRCLE', 'ARC', 'RECT', 'SOLIDREGION'):
            layer_id = {'TRACK': f[2], 'CIRCLE': f[5], 'ARC': f[2], 'RECT': f[5], 'SOLIDREGION': f[1]}[kind]
            layer = LAYERS.get(layer_id)
            if layer is None:
                key = f'{kind.lower()} on {SKIPPED.get(layer_id, "layer " + layer_id)}'
                skipped[key] = skipped.get(key, 0) + 1
                continue
            body = layer_id == '99'
            if kind == 'TRACK':
                pts = [at(*p) for p in _points(f[4])]
                for a, b in zip(pts, pts[1:]):
                    line(a, b, layer, float(f[1]) * UNIT)
                extent += pts if body else []
            elif kind == 'CIRCLE':
                (cx, cy), r = at(f[1], f[2]), float(f[3]) * UNIT
                graphics.append(
                    f'  (fp_circle (center {_f(cx)} {_f(cy)}) (end {_f(cx + r)} {_f(cy)}) '
                    f'(stroke (width {_f(float(f[4]) * UNIT)}) (type solid)) (fill none) (layer {_q(layer)}))'
                )
            elif kind == 'ARC':
                arc = _arc(f[4])
                if arc is None:
                    skipped['arc not understood'] = skipped.get('arc not understood', 0) + 1
                    continue
                s, m, e = (at(*p) for p in arc)
                graphics.append(
                    f'  (fp_arc (start {_f(s[0])} {_f(s[1])}) (mid {_f(m[0])} {_f(m[1])}) '
                    f'(end {_f(e[0])} {_f(e[1])}) (stroke (width {_f(float(f[1]) * UNIT)}) (type solid)) '
                    f'(layer {_q(layer)}))'
                )
            elif kind == 'RECT':
                (x, y), w, h = at(f[1], f[2]), float(f[3]) * UNIT, float(f[4]) * UNIT
                width = float(f[8]) * UNIT if len(f) > 8 and f[8] else 0.12
                graphics.append(
                    f'  (fp_rect (start {_f(x)} {_f(y)}) (end {_f(x + w)} {_f(y + h)}) '
                    f'(stroke (width {_f(width)}) (type solid)) (fill none) (layer {_q(layer)}))'
                )
                extent += [(x, y), (x + w, y + h)] if body else []
            else:  # SOLIDREGION on a drawing layer
                pts = _path_points(f[3])
                if not pts or len(pts) < 3 or (len(f) > 4 and f[4] == 'cutout'):
                    continue
                pts = [at(*p) for p in pts]
                graphics.append(
                    '  (fp_poly (pts '
                    + ' '.join(f'(xy {_f(x)} {_f(y)})' for x, y in pts)
                    + f') (stroke (width 0.05) (type solid)) (fill {"none" if body else "solid"}) '
                    f'(layer {_q(layer)}))'
                )
                extent += pts if body else []
        elif kind not in ('SVGNODE', 'TEXT'):
            skipped[kind.lower()] = skipped.get(kind.lower(), 0) + 1
    for key, n in sorted(skipped.items()):
        notes.append(
            f'not converted: {n} x {key}' + (' (check an exposed or odd-shaped pad)' if 'copper' in key else '')
        )
    if not pads:
        raise ValueError(f'{code or name}: the EasyEDA record has no pads')
    x1, y1 = min(p[0] for p in extent) - 0.25, min(p[1] for p in extent) - 0.25
    x2, y2 = max(p[0] for p in extent) + 0.25, max(p[1] for p in extent) + 0.25
    x1, y1, x2, y2 = (round(v / 0.01) * 0.01 for v in (x1, y1, x2, y2))
    graphics.append(
        f'  (fp_rect (start {_f(x1)} {_f(y1)}) (end {_f(x2)} {_f(y2)}) (stroke (width 0.05) (type solid)) '
        f'(fill none) (layer "F.CrtYd"))'
    )
    describe = f'{record.get("title", "")} {code}, converted from the {SOURCE}; personal use only'
    text = [
        f'(footprint {_q(name)}',
        '  (version 20240108)',
        '  (generator "pcbdc_easyeda")',
        '  (layer "F.Cu")',
        f'  (descr {_q(describe)})',
        '  (tags "EasyEDA personal-use")',
        f'  (property "Reference" "REF**" (at 0 {_f(y1 - 1)} 0) (layer "F.SilkS") '
        '(effects (font (size 1 1) (thickness 0.15))))',
        f'  (property "Value" {_q(name)} (at 0 {_f(y2 + 1)} 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
        f'  (property "Source" {_q(SOURCE + (" " + code if code else ""))} (at 0 0 0) (layer "F.Fab") (hide yes) '
        '(effects (font (size 1 1))))',
        '  (property "Use" "personal use only; do not publish or redistribute" (at 0 0 0) (layer "F.Fab") (hide yes) '
        '(effects (font (size 1 1))))',
        f'  (property "Licence" {_q(licence or TERMS)} (at 0 0 0) (layer "F.Fab") (hide yes) (effects (font (size 1 1))))',
        f'  (attr {"through_hole" if tht else "smd"})',
        f'  (fp_text user "Source: JLCEDA/EasyEDA Official Library" (at 0 {_f(y2 + 2.2)} 0) (layer "F.Fab") '
        '(effects (font (size 0.6 0.6) (thickness 0.09))))',
        *graphics,
        *pads,
        ')',
    ]
    return '\n'.join(text) + '\n', notes


def _pad(f: Sequence[str], at: _Frame, notes: list[str]) -> tuple[str, bool, list[tuple[float, float]]]:
    """(pad s-expression, whether it is a through-hole pad, its corners in mm) of one EasyEDA PAD shape."""
    shape, layer, number = f[1], f[6], f[8]
    x, y = at(f[2], f[3])
    w, h = float(f[4]) * UNIT, float(f[5]) * UNIT
    hole_r = float(f[9] or 0) * UNIT
    angle = float(f[11] or 0) if len(f) > 11 else 0.0
    hole_len = float(f[13] or 0) * UNIT if len(f) > 13 else 0.0
    plated = (f[15] if len(f) > 15 else 'Y') != 'N'
    points = [at(*p) for p in _points(f[10])] if len(f) > 10 and f[10] else []
    if layer == '11' or hole_r > 0:
        kind, layers, is_tht = ('thru_hole' if plated else 'np_thru_hole'), '"*.Cu" "*.Mask"', True
    elif layer == '2':
        kind, layers, is_tht = 'smd', '"B.Cu" "B.Paste" "B.Mask"', False
    else:
        kind, layers, is_tht = 'smd', '"F.Cu" "F.Paste" "F.Mask"', False
    kicad_angle = (-angle) % 360  # EasyEDA turns clockwise on its y-down canvas; KiCad counterclockwise
    primitive = ''
    if shape == 'RECT':
        fitted = _rect_pad(points)
        if fitted:
            w, h, kicad_angle = fitted
        kshape = 'rect'
    elif shape == 'OVAL':
        kshape = 'oval'
    elif shape == 'ELLIPSE':
        kshape = 'circle' if abs(w - h) < 1e-6 else 'oval'
    elif shape == 'POLYGON':
        fitted = _rect_pad(points)
        if fitted:
            kshape, (w, h, kicad_angle) = 'rect', fitted
        else:
            kshape, kicad_angle = 'custom', 0.0
            anchor = 0.2
            rel = ' '.join(f'(xy {_f(px - x)} {_f(py - y)})' for px, py in _simplify(points))
            primitive = (
                f' (options (clearance outline) (anchor circle)) (primitives (gr_poly (pts {rel}) '
                f'(width 0) (fill yes)))'
            )
            w = h = anchor
            notes.append(
                f'pad {number}: polygon pad written as a custom pad; pcbdc routes around its anchor only, '
                'check its clearance'
            )
    else:
        notes.append(f'pad {number}: unknown shape {shape}, written as a rectangle')
        kshape = 'rect'
    if kicad_angle % 90 and shape != 'RECT':
        notes.append(f'pad {number}: rotated {angle:g} degrees; check its direction in KiCad')
    drill = ''
    if is_tht:
        d = 2 * hole_r
        if hole_len > 0:
            long_, short = max(hole_len, d), min(hole_len, d)
            drill = f' (drill oval {_f(long_)} {_f(short)})' if w >= h else f' (drill oval {_f(short)} {_f(long_)})'
        else:
            drill = f' (drill {_f(d)})'
    rot = f' {_f(kicad_angle)}' if kicad_angle else ''
    pad = (
        f'  (pad {_q(number)} {kind} {kshape} (at {_f(x)} {_f(y)}{rot}) (size {_f(w)} {_f(h)}){drill} '
        f'(layers {layers}){primitive})'
    )
    r = math.hypot(w, h) / 2 if kicad_angle % 90 else 0
    corners = (
        points
        if points
        else (
            [(x - r, y - r), (x + r, y + r)]
            if r
            else [
                (x - (h if kicad_angle % 180 else w) / 2, y - (w if kicad_angle % 180 else h) / 2),
                (x + (h if kicad_angle % 180 else w) / 2, y + (w if kicad_angle % 180 else h) / 2),
            ]
        )
    )
    return pad, is_tht, corners
