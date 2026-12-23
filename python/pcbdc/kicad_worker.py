# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The part of the KiCad export and check that runs under KiCad's own Python.

This file is a script, not a module of the package. pcbdc.check starts it by path with KiCad's interpreter,
which has `pcbnew` but none of this package's dependencies. Its two siblings, audits.py and power_audit.py,
are imported by bare name from the script's own directory; nothing else of the package may be imported here.

A request is a JSON file with the paths of the compiled bundle, the board and the result:

  export    Build the board from the compiled design with the given poses and copper, save it, load it
            again and write the pad positions and an inspection of the saved board.
  inspect   (mode='inspect') Inspect a board that is already saved, after KiCad's DRC refilled its zones.
  extract   (mode='extract') The copper of some nets of a saved board, for the layout simulation (pcbdc.sim).
  rotate    (mode='rotate') A saved board turned about the origin by KiCad's rotation (pcbdc.panel).
  panel-outline (mode='panel-outline') The outline of a panel (pcbdc.panel) from its boards, tabs and channel.
  marks     (mode='marks') Add the pad-1 marks (marks.py) to a saved board and save it as request['marked'].

    <kicad python> kicad_worker.py request.json    # one request, then exit
    <kicad python> -u kicad_worker.py --serve      # one request path per line on stdin

In --serve mode every request is answered on stdout by a line 'PCBDC-DONE' or 'PCBDC-ERROR <traceback as
JSON>', so that the interpreter, pcbnew and the parsed footprints are reused between requests.

Parts
  1. Requests: run, serve
  2. Export: export_board and its build steps
  3. Inspection of a saved board: inspect_board
  4. Audits that read the board through pcbnew: copper rules, explicit copper, pin distances, placement
  5. What the pcbnew-free audits are given: copper_segments, pads_and_vias, measure_route_quality, own_holes, reference_cover,
     plane_copper, all_vias, net_regions, paste_apertures
  6. The copper of nets for the layout simulation: extract_copper
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pcbnew as pcb
from audits import (
    audit_diff_pairs,
    audit_impedances,
    audit_net_classes,
    audit_net_keepouts,
    audit_plane_paths,
    audit_power_width_currents,
    audit_power_widths,
    audit_reference_continuity,
    audit_sense_taps,
    audit_signal_paths,
    kicad_id,
    open_vias_in_paste,
    route_quality,
)
from power_audit import audit_power, filled_pieces, pour_island_members, strip_inside, trunk_pour_names
import marks

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Any

    from pcbdc.board import Report
    from pcbdc.compiler import Design

# The lines that end a request in --serve mode. pcbdc.check waits for the same two markers.
WORKER_DONE, WORKER_ERROR = 'PCBDC-DONE', 'PCBDC-ERROR '

# ---- Part 1: requests ----


def run(request: Mapping[str, Any]) -> None:
    """Carry out one request: an inspection of a saved board, or else an export."""
    if request.get('mode') == 'rotate':  # no bundle: a saved board turned about the origin (pcbdc.panel)
        board = pcb.LoadBoard(str(request['board']))
        angle = pcb.EDA_ANGLE(float(request['angle']), pcb.DEGREES_T)
        items = list(board.GetFootprints()) + list(board.GetTracks()) + list(board.Zones()) + list(board.GetDrawings())
        for item in items:
            item.Rotate(pcb.VECTOR2I(0, 0), angle)
        board.Save(str(request['output']))
        Path(request['result']).write_text(json.dumps(dict(items=len(items))) + '\n')
        return
    if request.get('mode') == 'panel-outline':  # no bundle: polygons of a panel (pcbdc.panel)
        Path(request['result']).write_text(json.dumps(panel_outline(request)) + '\n')
        return
    source = Path(request['bundle'])
    output = Path(request['output'])
    raw = (source / 'design.json').read_bytes()
    if request.get('json_sha256') and hashlib.sha256(raw).hexdigest() != request['json_sha256']:
        raise ValueError('Bundle changed after checkpoint export request')
    design = json.loads(raw)
    if request.get('mode') == 'extract':
        board = pcb.LoadBoard(str(output))
        result = extract_copper(board, design, request.get('nets'))
        result['board_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
        Path(request['result']).write_text(json.dumps(result) + '\n')
        return
    if request.get('mode') == 'marks':  # pad-1 marks on a saved board, saved as another file
        board = pcb.LoadBoard(str(output))
        job = SimpleNamespace(board=board, design=design, request=request)
        add_pad1_marks(job)
        pcb.SaveBoard(str(request['marked']), board)
        Path(request['result']).write_text(json.dumps(dict(pad1_marks=job.pad1_marks), indent=2) + '\n')
        return
    if request.get('mode') == 'inspect':
        result = inspect_board(pcb.LoadBoard(str(output)), design)
        result['board_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
        Path(request['result']).write_text(json.dumps(result, indent=2) + '\n')
        return
    export_board(request, design, source, output)


def serve() -> None:
    """One request path per stdin line; replies on a marker line so pcbnew's own
    console output cannot be mistaken for a result."""
    import traceback

    for line in sys.stdin:
        path = line.strip()
        if not path:
            continue
        try:
            run(json.loads(Path(path).read_text()))
            print(WORKER_DONE, flush=True)
        except Exception:
            print(WORKER_ERROR + json.dumps(traceback.format_exc()), flush=True)


def copper_layers(design: Design) -> list[int]:
    """pcbnew layer ids of the design's copper layers, front to back; a layer's index here is its index in
    the design."""
    return [pcb.F_Cu] + [getattr(pcb, 'In%d_Cu' % i) for i in range(1, len(design['layers']) - 1)] + [pcb.B_Cu]


# ---- Part 2: export ----


def export_board(request: Mapping[str, Any], design: Design, source: Path, output: Path) -> None:
    """Build the board in memory step by step, save it, and report what the saved file contains."""
    board = pcb.BOARD()
    board.SetCopperLayerCount(len(design['layers']))
    settings = board.GetDesignSettings()
    settings.SetBoardThickness(design['rules']['board_thickness_nm'])
    nets = []
    for net in design['nets']:
        item = pcb.NETINFO_ITEM(board, net['name'])
        board.Add(item)
        nets.append(item)
    layer_ids = copper_layers(design)
    job = SimpleNamespace(board=board, design=design, request=request, source=source, nets=nets, layer_ids=layer_ids)
    for step in (
        add_footprints,  # every component at its pose, pads bound to their nets
        add_pad1_marks,  # a fenced silkscreen ring beside pin 1 of every part whose orientation matters (marks.py)
        add_copper,  # the candidate's tracks and vias
        add_guide_drawings,  # global guides as drawings on user layers
        add_planes,  # the declared zones
        add_heat_spreaders,  # best-effort zones around hot parts
        add_keepouts,  # copper and RF exclusions as rule areas
        add_board_edge,  # outline and cutouts on Edge.Cuts
    ):
        step(job)
    pcb.SaveBoard(str(output), board)
    # Reload exact serialized geometry before comparing against the native DB.
    saved = pcb.LoadBoard(str(output))
    positions = {}
    for footprint in saved.GetFootprints():
        positions[footprint.GetReference()] = [
            dict(
                uuid=pad.m_Uuid.AsString(),
                number=pad.GetNumber(),
                x=pad.GetPosition().x,
                y=pad.GetPosition().y,
                size=[pad.GetSize().x, pad.GetSize().y],
                drill=[pad.GetDrillSize().x, pad.GetDrillSize().y],
                net=pad.GetNetname(),
                layers=[i for i, layer in enumerate(layer_ids) if pad.IsOnLayer(layer)],
            )
            for pad in footprint.Pads()
        ]
    result = dict(
        version=pcb.GetBuildVersion(),
        components=len(positions),
        pad_positions=positions,
        connectivity=inspect_board(saved, design),
        board_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
        status='export-reloaded; not DRC checked',
        pad1_marks=getattr(job, 'pad1_marks', None),
    )
    Path(request['result']).write_text(json.dumps(result, indent=2) + '\n')


def add_footprints(job: SimpleNamespace) -> None:
    """Load every component's footprint from its hashed asset, name it, bind its pads and place it."""
    design, source = job.design, job.source
    assets = {a['identity']: a for a in design['assets']}
    for component, pose in zip(design['components'], job.request['poses']):
        asset = design['assets'][component['asset']]
        path = source / asset['path']
        if hashlib.sha256(path.read_bytes()).hexdigest() != asset['sha256']:
            raise ValueError('Footprint asset digest mismatch')
        footprint = load_footprint(path)
        if footprint is None:
            raise ValueError('KiCad could not load ' + str(path))
        footprint.SetReference(component['reference'])
        footprint.SetValue(component['value'])
        # Keep component identities in the PCB, but omit crowded assembly labels
        # from silkscreen. Preserve authored legends, pin/polarity marks and Fab text.
        for field in (footprint.Reference(), footprint.Value()):
            if field.GetLayer() in (pcb.F_SilkS, pcb.B_SilkS):
                field.SetVisible(False)
        for item in footprint.GraphicalItems():
            if (
                isinstance(item, pcb.PCB_TEXT)
                and item.GetLayer() in (pcb.F_SilkS, pcb.B_SilkS)
                and any(token in item.GetText() for token in ('${REFERENCE}', '${VALUE}', '%R', '%V'))
            ):
                item.SetVisible(False)
        footprint.SetFPIDAsString(component['footprint'])
        footprint.SetUuid(pcb.KIID(kicad_id(design['name'], component['reference'])))
        job.board.Add(footprint)
        bind_pads(job, footprint, component)
        if pose['bottom']:
            footprint.Flip(pcb.VECTOR2I(0, 0), pcb.FLIP_DIRECTION_LEFT_RIGHT)
        footprint.SetOrientationDegrees(pose['angle_udeg'] / 1e6)
        footprint.SetPosition(pcb.VECTOR2I(pose['x'], pose['y']))
        metadata = json.loads(component['metadata_json'])
        footprint.SetExcludedFromBOM(metadata['exclude_from_bom'])
        footprint.SetExcludedFromPosFiles(metadata['exclude_from_position_files'])
        attach_models(footprint, metadata['models'], assets, source)


def add_pad1_marks(job: SimpleNamespace) -> None:
    """Draw marks.place's ring and fence (a polarized part: at its cathode, with a bar in the ring; a two-pad part: on
    its axis where it fits), or where no ring fits a bracket round the pad, in the silkscreen of every
    part the house places that needs one (marks.needs_mark). job.pad1_marks reports marked, bracket, no_room,
    not_needed and not_placed (excluded from the position files). Off with request pad1_marks=False."""
    design, board = job.design, job.board
    if not job.request.get('pad1_marks', True):
        job.pad1_marks = dict(enabled=False)
        return
    devices = json.loads(design.get('intent_json') or '{}').get('circuit_devices', {})
    nm = 1e-6

    def box(b) -> marks.Box:
        return marks.Box(b.GetX() * nm, b.GetY() * nm, (b.GetX() + b.GetWidth()) * nm, (b.GetY() + b.GetHeight()) * nm)

    def union(items) -> marks.Box | None:
        boxes = [box(i.GetBoundingBox()) for i in items]
        if not boxes:
            return None
        return marks.Box(
            min(b.x0 for b in boxes), min(b.y0 for b in boxes), max(b.x1 for b in boxes), max(b.y1 for b in boxes)
        )

    components = {c['reference']: c for c in design['components']}
    parts, footprints = [], {}
    for fp in board.GetFootprints():
        bottom = fp.IsFlipped()
        fab, court = (pcb.B_Fab, pcb.B_CrtYd) if bottom else (pcb.F_Fab, pcb.F_CrtYd)
        items = [i for i in fp.GraphicalItems() if isinstance(i, pcb.PCB_SHAPE)]  # not texts: ${REFERENCE} on F.Fab
        part = marks.Part(
            fp.GetReference(), [(p.GetNumber(), box(p.GetBoundingBox())) for p in fp.Pads()],
            union([i for i in items if i.GetLayer() == fab]), union([i for i in items if i.GetLayer() == court]), bottom,
            dict(placed=not fp.IsExcludedFromPosFiles()),
        )  # fmt: skip
        parts.append(part)
        footprints[part.ref] = fp
    edge = None
    vertices = (design.get('outline') or {}).get('vertices') or []
    if vertices:
        xs, ys = [v['x'] * nm for v in vertices], [v['y'] * nm for v in vertices]
        edge = marks.Box(min(xs), min(ys), max(xs), max(ys))
    report = dict(enabled=True, marked=[], bracket=[], no_room=[], not_needed=[], not_placed=[])
    for part in parts:
        component = components.get(part.ref)
        if component is None or not part.pads:
            continue
        if not part.extra['placed']:  # fitted by hand: not in the house's placement, its own silk guides the fitter
            report['not_placed'].append(part.ref)
            continue
        first, count = int(component['first_pad']), int(component['pad_count'])
        local = [(str(p['number']), str(p.get('net')), p['local']['x'] * nm, p['local']['y'] * nm, p['size']['x'] * nm,
                  p['size']['y'] * nm) for p in design['pads'][first: first + count] if p.get('number')]  # fmt: skip
        roles = {pin: role for role, pins in (devices.get(part.ref) or {}).get('roles', {}).items() for pin in pins}
        needed, why = marks.needs_mark(local, roles if part.ref in devices else None)
        if not needed:
            report['not_needed'].append(part.ref)
            continue
        part.extra['cathode'] = next((pin for pin, role in roles.items() if role == 'k'), None)  # polarized: the bar
        mark = marks.place(part, [o for o in parts if o is not part], edge)
        if mark is None:
            report['no_room'].append(part.ref)
            continue
        fp = footprints[part.ref]
        layer = pcb.B_SilkS if part.bottom else pcb.F_SilkS
        width = int(mark.size.width / nm)
        ring = pcb.PCB_SHAPE(fp, pcb.SHAPE_T_CIRCLE)
        ring.SetCenter(pcb.VECTOR2I(int(mark.centre[0] / nm), int(mark.centre[1] / nm)))
        ring.SetEnd(pcb.VECTOR2I(int((mark.centre[0] + mark.size.radius) / nm), int(mark.centre[1] / nm)))
        segments = []
        for x0, y0, x1, y1 in mark.fence + ([mark.bar] if mark.bar else []):
            s = pcb.PCB_SHAPE(fp, pcb.SHAPE_T_SEGMENT)
            s.SetLayer(layer)
            s.SetWidth(width)
            s.SetStart(pcb.VECTOR2I(int(x0 / nm), int(y0 / nm)))
            s.SetEnd(pcb.VECTOR2I(int(x1 / nm), int(y1 / nm)))
            segments.append(s)
        ring.SetLayer(layer)
        ring.SetWidth(width)
        for shape in ([ring] if mark.size.radius > 0 else []) + segments:
            fp.Add(shape)
        report['marked' if mark.size.radius > 0 else 'bracket'].append(part.ref)
    job.pad1_marks = report


def panel_outline(request: Mapping[str, Any]) -> Report:
    """pcbdc.panel's material with KiCad's polygon engine: boards and tabs ('boards'), or the box less the channels
    ('fill', 'frame'; the channels are the boards grown by the channel width, less the boards and the tabs).
    Returns {loops: [[x, y], ...] outlines and holes in mm, pieces: separate pieces of material, bbox}."""
    nm = 1e6

    def poly(points) -> pcb.SHAPE_POLY_SET:
        p = pcb.SHAPE_POLY_SET()
        p.NewOutline()
        for x, y in points:
            p.Append(int(round(x * nm)), int(round(y * nm)))
        return p

    def union(polys) -> pcb.SHAPE_POLY_SET:
        out = pcb.SHAPE_POLY_SET()
        for p in polys:
            out.BooleanAdd(p)
        return out

    def grown(p: pcb.SHAPE_POLY_SET, mm: float) -> pcb.SHAPE_POLY_SET:
        q = pcb.SHAPE_POLY_SET(p)
        try:
            q.Inflate(int(mm * nm), pcb.CORNER_STRATEGY_ROUND_ALL_CORNERS, int(0.005 * nm))
        except (TypeError, AttributeError):
            q.Inflate(int(mm * nm), 32)
        return q

    boards = union(poly(b) for b in request['boards'])
    tabs = union(poly(t) for t in request['tabs'])
    if request['material'] == 'boards':
        material = pcb.SHAPE_POLY_SET(boards)
        material.BooleanAdd(tabs)
    else:
        channels = union(grown(poly(b), request['channel']) for b in request['boards'])
        channels.BooleanSubtract(boards)
        channels.BooleanSubtract(tabs)
        x0, y0, x1, y1 = request['box']
        material = poly([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        material.BooleanSubtract(channels)
    # Material that holds no board and no tab end is waste nothing holds: milled away with the channels (a sliver
    # between two channels, a corner too thin for a tab), not left loose.
    probes = [pcb.VECTOR2I(int(round(x * nm)), int(round(y * nm))) for x, y in request.get('probes', [])]
    if probes:
        kept = pcb.SHAPE_POLY_SET()
        for i in range(material.OutlineCount()):
            if any(material.Contains(q, i) for q in probes):
                kept.AddOutline(material.Outline(i))
                for h in range(material.HoleCount(i)):
                    kept.AddHole(material.Hole(i, h))
        material = kept
    # The pieces without the tabs (every board and every waste piece apart) and which piece each probe lies in: what
    # pcbdc.panel's support analysis links with the tabs.
    if request['material'] == 'boards':
        apart = pcb.SHAPE_POLY_SET(boards)
    else:
        apart = poly([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        cut = union(grown(poly(b), request['channel']) for b in request['boards'])
        cut.BooleanSubtract(boards)
        apart.BooleanSubtract(cut)
    pieces, index = [], {}
    for i in range(apart.OutlineCount()):
        if probes and not any(apart.Contains(q, i) for q in probes):
            continue  # milled away with the channels (above)
        index[i] = len(index)
        chain = apart.Outline(i)
        b = chain.BBox()
        pieces.append(
            dict(
                area_mm2=abs(chain.Area()) / nm / nm,
                bbox=[b.GetX() / nm, b.GetY() / nm, (b.GetX() + b.GetWidth()) / nm, (b.GetY() + b.GetHeight()) / nm],
                outline=[[chain.CPoint(j).x / nm, chain.CPoint(j).y / nm] for j in range(chain.PointCount())],
            )
        )
    where = [index.get(next((i for i in range(apart.OutlineCount()) if apart.Contains(q, i)), -1), -1) for q in probes]
    loops = []
    for i in range(material.OutlineCount()):
        for chain in [material.Outline(i)] + [material.Hole(i, h) for h in range(material.HoleCount(i))]:
            loops.append([[chain.CPoint(j).x / nm, chain.CPoint(j).y / nm] for j in range(chain.PointCount())])
    box = material.BBox()
    return dict(
        loops=loops,
        apart=pieces,
        probes=where,
        pieces=material.OutlineCount(),
        bbox=[
            box.GetX() / nm,
            box.GetY() / nm,
            (box.GetX() + box.GetWidth()) / nm,
            (box.GetY() + box.GetHeight()) / nm,
        ],
    )


# Parsed footprints per verified asset path, reused by a persistent worker.
_FOOTPRINTS = {}


def load_footprint(path: Path) -> pcb.FOOTPRINT | None:
    """A fresh copy of the footprint at path; the parsed original is kept for the next request."""
    key = str(path)
    if key not in _FOOTPRINTS:
        _FOOTPRINTS[key] = pcb.FootprintLoad(str(path.parent), path.stem)
    cached = _FOOTPRINTS[key]
    if cached is None:
        return None
    try:
        return pcb.FOOTPRINT(cached)
    except Exception:
        _FOOTPRINTS.pop(key)
        return pcb.FootprintLoad(str(path.parent), path.stem)


def bind_pads(job: SimpleNamespace, footprint: pcb.FOOTPRINT, component: Mapping[str, Any]) -> None:
    """Give every pad of a loaded footprint the id and net of its terminal in the design. A pad is matched
    by the uuid recorded in its source, or else by number, position and size, which must be unambiguous."""
    design = job.design
    expected = design['pads'][component['first_pad'] : component['first_pad'] + component['pad_count']]
    by_uuid = {
        next((v[1] for v in json.loads(p['source_json']) if isinstance(v, list) and v[0] == 'uuid'), p['identity']): p
        for p in expected
    }
    actual = list(footprint.Pads())
    if len(actual) != len(expected):
        raise ValueError('KiCad footprint pad count changed')
    assigned = set()
    for pad in actual:
        terminal = by_uuid.get(pad.m_Uuid.AsString())
        if terminal is None:
            matches = [
                p
                for p in expected
                if p['identity'] not in assigned
                and p['number'] == pad.GetNumber()
                and p['local']['x'] == pad.GetPosition().x
                and p['local']['y'] == pad.GetPosition().y
                and p['size']['x'] == pad.GetSize().x
                and p['size']['y'] == pad.GetSize().y
            ]
            if len(matches) != 1:
                raise ValueError('Ambiguous physical pad identity in legacy footprint')
            terminal = matches[0]
        if terminal['identity'] in assigned:
            raise ValueError('Repeated physical pad identity')
        assigned.add(terminal['identity'])
        pad.SetUuid(pcb.KIID(kicad_id(design['name'], terminal['identity'])))
        if terminal.get('net', -1) >= 0:
            pad.SetNet(job.nets[terminal['net']])


def attach_models(
    footprint: pcb.FOOTPRINT, models: Iterable[Mapping[str, Any]], assets: Mapping[str, Mapping[str, Any]], source: Path
) -> None:
    """Replace the footprint's 3D models by the ones the compiler resolved and hashed."""
    footprint.Models().clear()
    for item in models:
        model = pcb.FP_3DMODEL()
        if item['asset']:
            asset = assets[item['asset']]
            model_path = source / asset['path']
            if hashlib.sha256(model_path.read_bytes()).hexdigest() != asset['sha256']:
                raise ValueError('Model asset digest mismatch')
            model.m_Filename = '${KIPRJMOD}/' + asset['path']
        else:
            model.m_Filename = item['uri']
        model.m_Offset = pcb.VECTOR3D(*item['offset'])
        model.m_Rotation = pcb.VECTOR3D(*item['rotation'])
        model.m_Scale = pcb.VECTOR3D(*item['scale'])
        footprint.Add3DModel(model)


def add_copper(job: SimpleNamespace) -> None:
    """The candidate's copper: an item with a drill is a through via, any other a track on its one layer."""
    board, layer_ids = job.board, job.layer_ids
    for copper in job.request.get('copper', []):
        if copper['drill_nm']:
            item = pcb.PCB_VIA(board)
            item.SetViaType(pcb.VIATYPE_THROUGH)
            item.SetLayerPair(pcb.F_Cu, pcb.B_Cu)
            item.SetDrill(copper['drill_nm'])
            item.SetPosition(pcb.VECTOR2I(copper['x1'], copper['y1']))
        else:
            item = pcb.PCB_TRACK(board)
            bit = next(i for i in range(len(layer_ids)) if copper['layers'] & (1 << i))
            item.SetLayer(layer_ids[bit])
            item.SetStart(pcb.VECTOR2I(copper['x1'], copper['y1']))
            item.SetEnd(pcb.VECTOR2I(copper['x2'], copper['y2']))
        item.SetWidth(copper['width_nm'])
        item.SetNet(job.nets[copper['net']])
        board.Add(item)


def add_guide_drawings(job: SimpleNamespace) -> None:
    """Global guides, when the request carries them: a line per guide segment, a small cross per via."""
    board = job.board
    for gi, guide in enumerate(job.request.get('global_guides', {}).get('guides', [])):
        # Guides are drawings on User layers. They never become PCB tracks.
        offsets = (
            [(-100000, 0, 100000, 0), (0, -100000, 0, 100000)]
            if guide['via']
            else [(0, 0, guide['x2'] - guide['x1'], guide['y2'] - guide['y1'])]
        )
        for oi, (ax, ay, bx, by) in enumerate(offsets):
            item = pcb.PCB_SHAPE(board)
            item.SetShape(pcb.SHAPE_T_SEGMENT)
            item.SetStart(pcb.VECTOR2I(guide['x1'] + ax, guide['y1'] + ay))
            item.SetEnd(pcb.VECTOR2I(guide['x1'] + bx, guide['y1'] + by))
            item.SetWidth(50000)
            item.SetLayer(getattr(pcb, 'User_9' if guide['via'] else 'User_' + str(guide['layer'] + 1)))
            item.SetUuid(pcb.KIID(kicad_id('guide', str(gi) + '/' + str(oi))))
            board.Add(item)


def add_planes(job: SimpleNamespace) -> None:
    """The declared planes as zones; a design without declared planes gets one zone per reference layer."""
    board, design, nets, layer_ids = job.board, job.design, job.nets, job.layer_ids
    declared_planes = design.get('planes')
    if declared_planes is None:
        declared_planes = [
            dict(
                net=l['reference_net'],
                layer=i,
                outline=design['outline'],
                holes=design['cutouts'],
                clearance_nm=design['rules']['clearance_nm'],
                min_thickness_nm=design['rules']['zone_min_thickness_nm'],
                thermal=True,
            )
            for i, l in enumerate(design['layers'])
            if l.get('reference_net', -1) >= 0
        ]
    for plane in declared_planes:
        zone = pcb.ZONE(board)
        zone.SetLayer(layer_ids[plane['layer']])
        zone.SetNet(nets[plane['net']])
        zone.SetLocalClearance(plane['clearance_nm'])
        zone.SetMinThickness(plane['min_thickness_nm'])
        zone.SetPadConnection(pcb.ZONE_CONNECTION_THERMAL if plane.get('thermal', True) else pcb.ZONE_CONNECTION_FULL)
        if 'name' in plane:
            zone.SetZoneName(plane['name'])
            zone.SetAssignedPriority(plane['priority'])
            zone.SetThermalReliefGap(plane['thermal_gap_nm'])
            zone.SetThermalReliefSpokeWidth(plane['thermal_spoke_width_nm'])
            zone.SetIslandRemovalMode(
                pcb.ISLAND_REMOVAL_MODE_ALWAYS if plane['remove_islands'] else pcb.ISLAND_REMOVAL_MODE_NEVER
            )
        outline = zone.Outline()
        outline.NewOutline()
        for p in plane['outline']['vertices']:
            outline.Append(p['x'], p['y'])
        for hole in plane['holes']:
            outline.NewHole()
            for p in hole['vertices']:
                outline.Append(p['x'], p['y'], 0, outline.HoleCount(0) - 1)
        board.Add(zone)


def add_heat_spreaders(job: SimpleNamespace) -> None:
    """Board.heat_spreader(): a best-effort filled zone around a placed part, on its pin's net. KiCad fills
    it around the existing copper when the board is checked (zones are refilled there)."""
    board, design, request, nets, layer_ids = job.board, job.design, job.request, job.nets, job.layer_ids
    for spreader in json.loads(design.get('intent_json') or '{}').get('heat_spreaders', []):
        ci = next((i for i, c in enumerate(design['components']) if c['reference'] == spreader['ref']), None)
        if ci is None:
            continue
        component = design['components'][ci]
        pose = request['poses'][ci]
        net = next(
            (
                design['pads'][i]['net']
                for i in range(component['first_pad'], component['first_pad'] + component['pad_count'])
                if design['pads'][i]['number'] == spreader['pin']
            ),
            -1,
        )
        if net < 0:
            continue
        for name in spreader['layers']:
            index = next((i for i, l in enumerate(design['layers']) if l['name'] == name), None)
            if index is None:
                continue
            zone = pcb.ZONE(board)
            zone.SetLayer(layer_ids[index])
            zone.SetNet(nets[net])
            zone.SetLocalClearance(design['rules']['clearance_nm'])
            zone.SetMinThickness(design['rules']['zone_min_thickness_nm'])
            zone.SetPadConnection(pcb.ZONE_CONNECTION_FULL)
            zone.SetZoneName('heat:' + spreader['ref'])
            zone.SetAssignedPriority(100)
            zone.SetIslandRemovalMode(pcb.ISLAND_REMOVAL_MODE_ALWAYS)
            outline = zone.Outline()
            outline.NewOutline()
            h = spreader['half_nm']
            for dx, dy in ((-h, -h), (h, -h), (h, h), (-h, h)):
                outline.Append(pose['x'] + dx, pose['y'] + dy)
            board.Add(zone)


def add_keepouts(job: SimpleNamespace) -> None:
    """Copper and RF exclusions as rule areas without tracks, vias or fill; an exclusion anchored to a
    component follows that component's pose."""
    board, design, request, layer_ids = job.board, job.design, job.request, job.layer_ids
    for exclusion in design['exclusions']:
        if exclusion['kind'] not in ('copper', 'rf'):
            continue
        zone = pcb.ZONE(board)
        zone.SetIsRuleArea(True)
        mask = pcb.LSET()
        for i, layer in enumerate(layer_ids):
            if exclusion['layer_mask'] & (1 << i):
                mask.AddLayer(layer)
        zone.SetLayerSet(mask)
        zone.SetDoNotAllowTracks(True)
        zone.SetDoNotAllowVias(True)
        zone.SetDoNotAllowZoneFills(True)
        zone.SetDoNotAllowPads(False)
        zone.SetDoNotAllowFootprints(False)
        zone.SetZoneName(exclusion['reason'])
        zone.Outline().NewOutline()
        pose = request['poses'][exclusion['anchor']] if exclusion['anchor'] >= 0 else None
        for p in exclusion['polygon']['vertices']:
            x, y = p['x'], p['y']
            if pose:
                y *= -1 if pose['bottom'] else 1
                a = pose['angle_udeg'] * math.pi / 180000000
                x, y = (
                    round(pose['x'] + math.cos(a) * x + math.sin(a) * y),
                    round(pose['y'] - math.sin(a) * x + math.cos(a) * y),
                )
            zone.Outline().Append(x, y)
        board.Add(zone)


def add_board_edge(job: SimpleNamespace) -> None:
    """Outline and cutouts as segments on Edge.Cuts."""
    board, design = job.board, job.design
    for contour in [design['outline'], *design['cutouts']]:
        vertices = contour['vertices']
        for a, b in zip(vertices, vertices[1:] + vertices[:1]):
            edge = pcb.PCB_SHAPE(board)
            edge.SetShape(pcb.SHAPE_T_SEGMENT)
            edge.SetStart(pcb.VECTOR2I(a['x'], a['y']))
            edge.SetEnd(pcb.VECTOR2I(b['x'], b['y']))
            edge.SetWidth(50_000)
            edge.SetLayer(pcb.Edge_Cuts)
            board.Add(edge)


# ---- Part 3: inspection of a saved board ----


def inspect_board(board: pcb.BOARD, design: Design) -> Report:
    """Everything the check needs to know about a saved board: which pads KiCad connects, the zones, the
    assembly sides and the results of every audit. With filled zones when the board has them."""
    board.BuildConnectivity()
    segments = copper_segments(board, design, board.GetTracks())
    pads, vias = pads_and_vias(board)
    covered, reference = reference_cover(board, design)
    groups = connected_groups(board, design)
    zones = saved_zones(board, design)
    sides = {
        f.GetReference(): dict(bottom=f.IsFlipped(), smd=any(p.GetAttribute() == pcb.PAD_ATTRIB_SMD for p in f.Pads()))
        for f in board.GetFootprints()
    }
    joined, holes = plane_copper(board, design), all_vias(board)
    power = audit_power(board, design)
    carried = power.pop('segment_currents', None)
    result = dict(
        groups=groups,
        planes=zones,
        assembly_sides=sides,
        scope='exact saved board; includes filled zones if present',
        power=power,
        pin_proximity=audit_pin_proximity(board, design),
        relative_placement=audit_relative_placement(board, design),
        power_widths=audit_power_widths(design, segments, carried, pads, vias),
        power_width_currents=audit_power_width_currents(design, segments, carried),
        diff_pairs=audit_diff_pairs(design, segments),
        critical_nets=audit_net_classes(design, segments, vias, zones),
        signal_paths=audit_signal_paths(design, segments, vias, pads, zones),
        plane_paths=audit_plane_paths(design, joined, strip_inside),
        sense_taps=audit_sense_taps(design, joined),
        net_keepouts=audit_net_keepouts(design, segments, holes, net_regions(board, design)),
        paste_vias=open_vias_in_paste(design, [v for net in holes.values() for v in net], paste_apertures(board)),
        reference_continuity=audit_reference_continuity(design, segments, covered, reference, own_holes(board, design)),
        impedances=audit_impedances(design, segments, covered.planes_at),
        **audit_copper(board, design),
    )
    result['explicit_copper'] = audit_explicit_copper(board, design)
    result['route_quality'] = measure_route_quality(design, segments, pads, vias)
    return result


def connected_groups(board: pcb.BOARD, design: Design) -> list[Report]:
    """[dict(net, pads)]: the pads of each net that KiCad's connectivity joins, as pad indices of the design."""
    connectivity = board.GetConnectivity()
    identities = {kicad_id(design['name'], p['identity']): i for i, p in enumerate(design['pads'])}
    actual = {p.m_Uuid.AsString(): p for f in board.GetFootprints() for p in f.Pads()}
    groups = []
    seen = set()
    for key, index in sorted(identities.items(), key=lambda pair: pair[1]):
        if index in seen or design['pads'][index].get('net', -1) < 0:
            continue
        members = {index}
        for item in connectivity.GetConnectedItems(actual[key]):
            identity = item.m_Uuid.AsString()
            if identity in identities:
                members.add(identities[identity])
        seen.update(members)
        groups.append(dict(net=design['pads'][index]['net'], pads=sorted(members)))
    return groups


def saved_zones(board: pcb.BOARD, design: Design) -> list[Report]:
    """One row per copper zone of the saved board with its rules, outline and number of filled regions."""
    layers = copper_layers(design)
    zones = []
    for zone in board.Zones():
        if zone.GetIsRuleArea():
            continue
        outline = zone.Outline()

        def points(contour):
            return [dict(x=contour.CPoint(i).x, y=contour.CPoint(i).y) for i in range(contour.PointCount())]

        zones.append(
            dict(
                name=zone.GetZoneName(),
                net=zone.GetNetname(),
                layer=layers.index(zone.GetLayer()),
                clearance_nm=zone.GetLocalClearance(),
                min_thickness_nm=zone.GetMinThickness(),
                thermal=zone.GetPadConnection() == pcb.ZONE_CONNECTION_THERMAL,
                thermal_gap_nm=zone.GetThermalReliefGap(),
                thermal_spoke_width_nm=zone.GetThermalReliefSpokeWidth(),
                priority=zone.GetAssignedPriority(),
                remove_islands=zone.GetIslandRemovalMode() == pcb.ISLAND_REMOVAL_MODE_ALWAYS,
                outline=points(outline.COutline(0)),
                holes=[points(outline.CHole(0, i)) for i in range(outline.HoleCount(0))],
            )
        )
        filled = zone.GetFilledPolysList(zone.GetLayer())
        zones[-1]['filled_regions'] = filled.OutlineCount()
    return zones


# ---- Part 4: audits that read the board through pcbnew ----


def audit_copper(board: pcb.BOARD, design: Design) -> Report:
    """Independent audit of rules not fully covered by ordinary electrical DRC: every track and via against
    its net's width and layer policy and the fabrication limits, and every via against the same-net SMD pads
    it sits too close to. Returns dict(copper=[item], rule_findings=[finding])."""
    layers = copper_layers(design)
    nets = {n['name']: i for i, n in enumerate(design['nets'])}
    rules = design['rules']
    copper = []
    failures = []
    via_in_pad = {
        (design['components'][p['component']]['reference'], p['number']) for p in design['pads'] if p.get('via_in_pad')
    }
    smd = []
    exempt = set()
    for f in board.GetFootprints():
        for p in f.Pads():
            if p.GetAttribute() != pcb.PAD_ATTRIB_SMD:
                continue
            smd.append(p)
            if (f.GetReference(), p.GetNumber()) in via_in_pad:
                exempt.add(p.m_Uuid.AsString())
    for track in board.GetTracks():
        net = nets.get(track.GetNetname(), -1)
        via = isinstance(track, pcb.PCB_VIA)
        a, b = track.GetStart(), track.GetEnd()
        mask = (1 << len(layers)) - 1 if via else 1 << layers.index(track.GetLayer())
        copper.append(
            dict(
                x1=a.x,
                y1=a.y,
                x2=b.x,
                y2=b.y,
                width_nm=track.GetWidth(),
                drill_nm=track.GetDrillValue() if via else 0,
                net=net,
                layers=mask,
            )
        )
        if net < 0:
            failures.append(dict(kind='unknown-copper-net', uuid=track.m_Uuid.AsString()))
            continue
        policy = design['nets'][net]
        if not via and (
            track.GetWidth() < policy['width_nm']
            or mask & ~policy['allowed_layers']
            or not design['layers'][layers.index(track.GetLayer())]['routing']
        ):
            failures.append(dict(kind='net-width-or-layer-policy', net=net, uuid=track.m_Uuid.AsString()))
        if via:
            if (
                track.GetWidth() < rules['via_diameter_nm']
                or track.GetDrillValue() < rules['min_hole_nm']
                or track.GetWidth() - track.GetDrillValue() < 2 * rules['annular_nm']
            ):
                failures.append(dict(kind='via-fabrication-policy', net=net, uuid=track.m_Uuid.AsString()))
            for pad in smd:
                if pad.GetNetname() != track.GetNetname():
                    continue
                if pad.m_Uuid.AsString() in exempt:
                    continue
                distance = pad_edge_distance(pad, a)
                if distance is None:
                    failures.append(dict(kind='unsupported-independent-pad-spacing-audit', pad=pad.m_Uuid.AsString()))
                    continue
                if distance + 2 < track.GetWidth() / 2 + rules['same_net_pad_clearance_nm']:
                    failures.append(
                        dict(
                            kind='same-net-via-to-smd-assembly-clearance',
                            net=net,
                            via=track.m_Uuid.AsString(),
                            pad=pad.m_Uuid.AsString(),
                        )
                    )
    return dict(copper=copper, rule_findings=failures)


def pad_edge_distance(pad: pcb.PAD, point: pcb.VECTOR2I) -> float | None:
    """Distance in nm from a point to the edge of a rectangular, round, oval or rounded pad (negative
    inside the pad); None for any other pad shape."""
    shape = pad.GetShape()
    if shape == pcb.PAD_SHAPE_RECT:
        corner = 0
    elif shape in (pcb.PAD_SHAPE_CIRCLE, pcb.PAD_SHAPE_OVAL):
        corner = min(pad.GetSize().x, pad.GetSize().y) / 2
    elif shape == pcb.PAD_SHAPE_ROUNDRECT:
        corner = pad.GetRoundRectCornerRadius()
    else:
        return None
    p = pad.GetPosition()
    angle = pad.GetOrientationDegrees() * math.pi / 180
    dx, dy = point.x - p.x, point.y - p.y
    x = math.cos(angle) * dx - math.sin(angle) * dy
    y = math.sin(angle) * dx + math.cos(angle) * dy
    return (
        math.hypot(max(0, abs(x) - pad.GetSize().x / 2 + corner), max(0, abs(y) - pad.GetSize().y / 2 + corner))
        - corner
    )


def audit_explicit_copper(board: pcb.BOARD, design: Design) -> list[Report]:
    """Independent terminal groups from exact saved copper: a union-find over direct track/via/pad
    contacts (GetConnectedTracks/GetConnectedPads) on the live board. Pours are absent except the
    filled islands of the net's own trunk pours (planes declared with trunk=True): each island joins the vias,
    solidly connected pads and track ends that lie in it. No second board is loaded; reloading the
    open file corrupted the persistent worker."""
    required = {i for i, n in enumerate(design['nets']) if n.get('require_explicit_copper')}
    if not required:
        return []
    connectivity = board.GetConnectivity()
    identities = {
        kicad_id(design['name'], p['identity']): i for i, p in enumerate(design['pads']) if p['net'] in required
    }
    pads = {p.m_Uuid.AsString(): p for f in board.GetFootprints() for p in f.Pads()}
    codes = {pads[k].GetNetCode() for k in identities if k in pads}
    items = {k: p for k, p in pads.items() if p.GetNetCode() in codes}
    items.update({t.m_Uuid.AsString(): t for t in board.GetTracks() if t.GetNetCode() in codes})
    parent = {k: k for k in items}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for key, item in items.items():
        for other in [*connectivity.GetConnectedTracks(item), *connectivity.GetConnectedPads(item)]:
            k2 = other.m_Uuid.AsString()
            if k2 in items and other.GetNetCode() == item.GetNetCode():
                parent[find(key)] = find(k2)
    trunks = trunk_pour_names(design)
    for zone in board.Zones():
        if zone.GetIsRuleArea() or zone.GetZoneName() not in trunks or zone.GetNetCode() not in codes:
            continue
        solid = zone.GetPadConnection() == pcb.ZONE_CONNECTION_FULL
        copper = copper_layers(design)
        for layer in copper:
            if not zone.IsOnLayer(layer) or not zone.HasFilledPolysForLayer(layer):
                continue
            pieces = filled_pieces(zone, layer)
            contacts = []
            for key, item in items.items():
                if item.GetNetCode() != zone.GetNetCode() or not item.IsOnLayer(layer):
                    continue
                if isinstance(item, pcb.PCB_VIA) or (solid and isinstance(item, pcb.PAD)):
                    contacts.append((key, (item.GetPosition().x, item.GetPosition().y)))
                elif isinstance(item, pcb.PCB_TRACK):
                    contacts += [(key, (e.x, e.y)) for e in (item.GetStart(), item.GetEnd())]
            for keys in pour_island_members(pieces, contacts):
                for key in keys[1:]:
                    parent[find(key)] = find(keys[0])
    groups = {n: {} for n in required}
    for identity, index in sorted(identities.items(), key=lambda pair: pair[1]):
        root = find(identity) if identity in items else identity
        groups[design['pads'][index]['net']].setdefault(root, []).append(index)

    def scope(n):
        names = sorted(p['name'] for p in design.get('planes', []) if p.get('trunk') and p['net'] == n)
        return 'Exact saved KiCad tracks, vias and pads' + (
            '; filled islands of trunk pour(s) ' + ', '.join(names) + ' included, all other pours excluded'
            if names
            else '; all pours excluded'
        )

    return [
        dict(
            net=n,
            net_name=design['nets'][n]['name'],
            groups=sorted(groups[n].values()),
            status='pass' if len(groups[n]) <= 1 else 'fail',
            scope=scope(n),
        )
        for n in sorted(required)
    ]


def audit_pin_proximity(board: pcb.BOARD, design: Design) -> list[Report]:
    """Measure exact serialized KiCad pad centers, independently of native poses."""
    pads = {}
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            pads.setdefault(footprint.GetReference() + '.' + pad.GetNumber(), []).append(pad.GetPosition())
    rows = []
    for item in json.loads(design['intent_json']).get('pin_proximity', []):
        a, b = pads.get(item['a'], []), pads.get(item['b'], [])
        distance = min((math.hypot(p.x - q.x, p.y - q.y) for p in a for q in b), default=None)
        rows.append(
            dict(
                item,
                distance_nm=distance,
                status='unverified' if distance is None else 'pass' if distance <= item['maximum_nm'] else 'fail',
                scope='saved pad-center distance only; not routed loop or return-path qualification',
            )
        )
    return rows


def audit_relative_placement(board: pcb.BOARD, design: Design) -> list[Report]:
    """Footprint-origin offsets b - a on the saved board against declared ranges."""
    at = {f.GetReference(): f.GetPosition() for f in board.GetFootprints()}
    rows = []
    for item in json.loads(design['intent_json']).get('relative_placement', []):
        a, b = at.get(item['a']), at.get(item['b'])
        if a is None or b is None:
            rows.append(dict(item, status='unverified', scope='footprint missing'))
            continue
        dx, dy = b.x - a.x, b.y - a.y
        ok = all(r is None or r[0] - 1000 <= v <= r[1] + 1000 for v, r in ((dx, item['dx_nm']), (dy, item['dy_nm'])))
        ok = ok and (item['max_distance_nm'] is None or math.hypot(dx, dy) <= item['max_distance_nm'] + 1000)
        rows.append(
            dict(
                item,
                offset_nm=[dx, dy],
                distance_nm=math.hypot(dx, dy),
                status='pass' if ok else 'fail',
                scope='saved footprint-origin offset',
            )
        )
    return rows


# ---- Part 5: what the pcbnew-free audits are given ----


def copper_segments(
    board: pcb.BOARD, design: Design, tracks: Iterable[pcb.PCB_TRACK]
) -> dict[str, list[tuple[int, int, int, int, int, int]]]:
    """{net name: [(x1,y1,x2,y2,width_nm,layer_index)]} of tracks and arcs (chord); vias excluded."""
    layers = copper_layers(design)
    out = {}
    for item in tracks:
        if isinstance(item, pcb.PCB_VIA) or item.GetLayer() not in layers:
            continue
        a, b = item.GetStart(), item.GetEnd()
        out.setdefault(item.GetNetname(), []).append(
            (a.x, a.y, b.x, b.y, item.GetWidth(), layers.index(item.GetLayer()))
        )
    return out


def pads_and_vias(board: pcb.BOARD) -> tuple[list[Report], dict[str, list[tuple[int, int]]]]:
    """The `pads` and `vias` that audits.route_quality and audits.audit_power_widths take, from the saved board."""
    pads, vias = [], {}
    for f in board.GetFootprints():
        for p in f.Pads():
            box = p.GetBoundingBox()
            pads.append(
                dict(
                    component=f.GetReference(),
                    number=p.GetNumber(),
                    net=p.GetNetname(),
                    x=box.GetX() + box.GetWidth() / 2,
                    y=box.GetY() + box.GetHeight() / 2,
                    w=box.GetWidth(),
                    h=box.GetHeight(),
                    copper=p.GetAttribute() != pcb.PAD_ATTRIB_NPTH,
                )
            )
    for item in board.GetTracks():
        if isinstance(item, pcb.PCB_VIA):
            at = item.GetPosition()
            vias.setdefault(item.GetNetname(), []).append((at.x, at.y))
    return pads, vias


def measure_route_quality(design: Design, segments: Mapping[str, Any], pads, vias) -> Report:
    """route_quality of the saved board (audits.py Part 5). It is a measurement for ranking boards and for soft
    rows; it never decides a verdict, so a failure to measure is recorded in the result as `error`, which the
    check reports as unverified rows, and the rest of the inspection goes on."""
    try:
        return route_quality(design, segments, pads, vias)
    except Exception as error:  # noqa: BLE001 - recorded, not hidden: see the docstring
        return dict(error=f'{type(error).__name__}: {error}')


def own_holes(board: pcb.BOARD, design: Design, margin_nm: int = 100000) -> dict[str, list[tuple[int, int, int]]]:
    """{net name: [(x,y,radius_nm)]}: the clearance hole each via and plated through-hole pad cuts in a plane of
    another net (copper radius + largest declared plane clearance + sampling margin)."""
    clearance = max((p.get('clearance_nm', 0) for p in design.get('planes', [])), default=0) + margin_nm
    out = {}
    for item in board.GetTracks():
        if not isinstance(item, pcb.PCB_VIA):
            continue
        try:
            width = item.GetWidth(pcb.F_Cu)
        except TypeError:
            width = item.GetWidth()
        at = item.GetPosition()
        out.setdefault(item.GetNetname(), []).append((at.x, at.y, width // 2 + clearance))
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            if pad.GetAttribute() != pcb.PAD_ATTRIB_PTH or not pad.GetNetname():
                continue
            try:
                size = pad.GetSize(pcb.F_Cu)
            except TypeError:
                size = pad.GetSize()
            at = pad.GetPosition()
            out.setdefault(pad.GetNetname(), []).append((at.x, at.y, max(size.x, size.y) // 2 + clearance))
    return out


def reference_cover(board: pcb.BOARD, design: Design) -> tuple[Callable[..., bool | None], list[str | None]]:
    """(covered(layer,x,y), reference net per layer) over filled reference zones; None when unfilled."""
    layers = copper_layers(design)
    # Any single-net pour on a layer is a reference candidate here (its filled polygons decide
    # coverage); layers[].reference_net stays the placement engine's stricter reserved-plane notion.
    reference = _reference_names(design)
    fills = {}
    for j, net in enumerate(reference):
        if not net:
            continue
        polys = [
            z.GetFilledPolysList(layers[j])
            for z in board.Zones()
            if not z.GetIsRuleArea() and z.GetNetname() == net and z.IsOnLayer(layers[j])
        ]
        polys = [q for q in polys if q.OutlineCount()]
        fills[j] = polys or None
    # Stackup dielectrics, when the board declares them: distance between two copper layers' facing sides.
    stack = json.loads(design.get('intent_json') or '{}').get('stackup') or {}
    gaps = stack.get('dielectric_nm') or []
    metal = stack.get('copper_nm') or [0] * len(layers)

    def distance(a, b):
        lo, hi = sorted((a, b))
        return sum(gaps[lo:hi]) + sum(metal[lo + 1 : hi]) if len(gaps) == len(layers) - 1 else None

    def candidates(layer, max_distance_nm):
        # Without a distance limit (or stackup data): the adjacent layers. With one: the nearest reference
        # layer on each side, adjacent or not, if it lies within the limit.
        if max_distance_nm is None or len(gaps) != len(layers) - 1:
            return [j for j in (layer - 1, layer + 1) if 0 <= j < len(layers) and reference[j]]
        found = []
        for step in (-1, 1):
            j = layer + step
            while 0 <= j < len(layers) and not reference[j]:
                j += step
            if 0 <= j < len(layers) and distance(layer, j) <= max_distance_nm:
                found.append(j)
        return found

    def covered(layer, x, y, max_distance_nm=None):
        neighbours = candidates(layer, max_distance_nm)
        if not neighbours:
            return False
        decided = False
        for j in neighbours:
            if fills.get(j) is None:
                continue
            decided = True
            if any(q.Contains(pcb.VECTOR2I(int(x), int(y))) for q in fills[j]):
                return True
        return False if decided else None

    def planes_at(layer, x, y):
        # The nearest layer on each side whose filled reference zone covers the point, for the impedance audit;
        # decided is False when a reference layer on the way has no fill yet.
        found, decided = [], True
        for step in (-1, 1):
            j, hit = layer + step, None
            while 0 <= j < len(layers) and hit is None:
                if reference[j]:
                    if fills.get(j) is None:
                        decided = False
                    elif any(q.Contains(pcb.VECTOR2I(int(x), int(y))) for q in fills[j]):
                        hit = j
                j += step
            found.append(hit)
        return found[0], found[1], decided

    covered.planes_at = planes_at
    # Per layer: distance to the nearest reference layer (None without stackup data or without a plane).
    covered.plane_distance_nm = [
        min(
            (distance(i, j) for j, net in enumerate(reference) if net and j != i and distance(i, j) is not None),
            default=None,
        )
        for i in range(len(layers))
    ]
    return covered, reference


def plane_copper(board: pcb.BOARD, design: Design) -> Report:
    """extract_copper of the nets a plane_path or a sense_tap names, with what their audits need besides: the box of each
    pad, and for each zone its filled pieces, thermal gap and spoke width (None: pads are joined solidly)."""
    intent = json.loads(design['intent_json'])
    wanted = {item['net'] for key in ('plane_paths', 'sense_taps') for item in intent.get(key, [])}
    if not wanted:
        return dict(nets={})
    found = extract_copper(board, design, wanted)
    boxes = {p.m_Uuid.AsString(): p.GetBoundingBox() for f in board.GetFootprints() for p in f.Pads()}
    zones, layers = {z.m_Uuid.AsString(): z for z in board.Zones()}, copper_layers(design)
    for net in found['nets'].values():
        for pad in net['pads']:
            box = boxes[pad['id']]
            pad['box'] = [box.GetX(), box.GetY(), box.GetX() + box.GetWidth(), box.GetY() + box.GetHeight()]
        for row in net['zones']:
            zone = zones[row['id'].rpartition(':')[0]]
            solid = zone.GetPadConnection() == pcb.ZONE_CONNECTION_FULL
            row.update(
                pieces=filled_pieces(zone, layers[row['layer']]),
                gap_nm=0 if solid else zone.GetThermalReliefGap(),
                spoke_nm=None if solid else zone.GetThermalReliefSpokeWidth(),
            )
    return found


def all_vias(board: pcb.BOARD) -> dict[str, list[Report]]:
    """{net: [{at, diameter, drill}]} of every via."""
    found = {}
    for item in board.GetTracks():
        if isinstance(item, pcb.PCB_VIA):
            at = item.GetPosition()
            try:
                width = item.GetWidth(pcb.F_Cu)
            except TypeError:  # KiCad 8 has one width for all layers
                width = item.GetWidth()
            found.setdefault(item.GetNetname(), []).append(
                dict(at=[at.x, at.y], diameter=width, drill=item.GetDrillValue())
            )
    return found


def net_regions(board: pcb.BOARD, design: Design) -> list[Report]:
    """The regions of Board.keep_nets_out where their parts stand on the saved board: {id, points, layers, filled {net:
    mm2 of zone fill inside}, pads ['REF.PAD' of the nets inside]}."""
    names, layers = [n['name'] for n in design['nets']], copper_layers(design)
    feet = {f.GetReference(): f for f in board.GetFootprints()}
    rows = []
    for region in design['exclusions']:
        if region['kind'] != 'net-copper':
            continue
        points = [(p['x'], p['y']) for p in region['polygon']['vertices']]
        if region['anchor'] >= 0:
            foot = feet.get(design['components'][region['anchor']]['reference'])
            if foot is None:
                rows.append(dict(id=region['reason'], points=[], layers=[], filled={}, pads=[]))
                continue
            at, a, flip = foot.GetPosition(), math.radians(foot.GetOrientationDegrees()), -1 if foot.IsFlipped() else 1
            points = [
                (
                    round(at.x + math.cos(a) * x + math.sin(a) * y * flip),
                    round(at.y - math.sin(a) * x + math.cos(a) * y * flip),
                )
                for x, y in points
            ]
        nets = {names[i] for i in region['nets']}
        shape = lambda: _polygon_set(points)
        within = [i for i in range(len(layers)) if region['layer_mask'] & (1 << i)]
        filled = {}
        for zone in board.Zones():
            for i in within if not zone.GetIsRuleArea() and zone.GetNetname() in nets else ():
                if zone.IsOnLayer(layers[i]) and zone.HasFilledPolysForLayer(layers[i]):
                    area = _overlap(shape(), zone.GetFilledPolysList(layers[i])) / 1e12
                    if area > 1e-4:
                        filled[zone.GetNetname()] = filled.get(zone.GetNetname(), 0) + area
        pads = set()
        for ref, foot in feet.items():
            for pad in foot.Pads():
                for i in within if pad.GetNetname() in nets else ():
                    if pad.IsOnLayer(layers[i]):
                        copper = pcb.SHAPE_POLY_SET()
                        pad.TransformShapeToPolygon(copper, layers[i], 0, 5000, pcb.ERROR_INSIDE)
                        if _overlap(shape(), copper) > 1e8:
                            pads.add(f'{ref}.{pad.GetNumber()}')
        rows.append(dict(id=region['reason'], points=points, layers=within, filled=filled, pads=sorted(pads)))
    return rows


def _polygon_set(points) -> pcb.SHAPE_POLY_SET:
    found = pcb.SHAPE_POLY_SET()
    found.NewOutline()
    for x, y in points:
        found.Append(x, y)
    return found


def _overlap(first: pcb.SHAPE_POLY_SET, second: pcb.SHAPE_POLY_SET) -> float:
    """The area two polygon sets share, in nm2; `first` is changed."""
    try:
        first.BooleanIntersection(second)
    except TypeError:
        first.BooleanIntersection(second, pcb.SHAPE_POLY_SET.PM_FAST)
    return first.Area()


def paste_apertures(board: pcb.BOARD) -> list[Report]:
    """[{ref, points}]: the outline of every solder paste opening on the saved board, those of pads without copper too."""
    found = []
    for foot in board.GetFootprints():
        for pad in foot.Pads():
            for layer in (pcb.F_Paste, pcb.B_Paste):
                if not pad.IsOnLayer(layer):
                    continue
                shape, margin = pcb.SHAPE_POLY_SET(), pad.GetSolderPasteMargin(layer)
                pad.TransformShapeToPolygon(shape, layer, min(margin.x, margin.y), 5000, pcb.ERROR_INSIDE)
                for i in range(shape.OutlineCount()):
                    line = shape.Outline(i)
                    points = [(line.CPoint(k).x, line.CPoint(k).y) for k in range(line.PointCount())]
                    found.append(dict(ref=foot.GetReference(), points=points))
    return found


def _reaches_fill(zone: pcb.ZONE, layer: int, fill: pcb.SHAPE_POLY_SET, item: pcb.BOARD_CONNECTED_ITEM) -> bool:
    """Whether a via or pad of the zone's net touches its fill on a layer: the fill reaches within the item's own
    size plus the thermal relief gap of its centre (a thermal relief leaves a ring around it, joined by spokes)."""
    at = item.GetPosition()
    if fill.Contains(at):
        return True
    try:
        size = (
            item.GetWidth(layer) if isinstance(item, pcb.PCB_VIA) else max(item.GetSize(layer).x, item.GetSize(layer).y)
        )
    except TypeError:
        size = item.GetWidth() if isinstance(item, pcb.PCB_VIA) else max(item.GetSize().x, item.GetSize().y)
    reach = size // 2 + zone.GetThermalReliefGap() + 50000
    return any(
        fill.Contains(
            pcb.VECTOR2I(int(at.x + reach * math.cos(k * math.pi / 8)), int(at.y + reach * math.sin(k * math.pi / 8)))
        )
        for k in range(16)
    )


def _reference_names(design: Design) -> list[str | None]:
    """The net of each layer's single-net pour, or None: the reference planes of reference_cover."""
    names = {i: n['name'] for i, n in enumerate(design['nets'])}
    by_layer = {}
    for plane in design.get('planes', []):
        net = names.get(plane['net']) if isinstance(plane['net'], int) else plane['net']
        by_layer.setdefault(plane['layer'], set()).add(net)
    return [next(iter(by_layer[i])) if len(by_layer.get(i, ())) == 1 else None for i in range(len(design['layers']))]


# ---- Part 6: the copper of nets for the layout simulation ----


def extract_copper(board: pcb.BOARD, design: Design, nets: Iterable[str] | None = None) -> Report:
    """The copper of the named nets (all with copper when None) as plain data for pcbdc.sim.extract, which builds
    the electrical network from it: per net its pads, tracks (arcs along their chord), vias and filled zones, the
    pairs of objects KiCad reports in direct contact, and for every track the reference planes under its middle.
    Coordinates and sizes in nm, layers as indices of the design."""
    board.BuildConnectivity()
    connectivity = board.GetConnectivity()
    layers = copper_layers(design)
    covered, _ = reference_cover(board, design)
    wanted = None if nets is None else set(nets)
    out = {}

    def entry(net):
        return out.setdefault(net, dict(pads=[], tracks=[], vias=[], zones=[], contacts=[]))

    items = []
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            net = pad.GetNetname()
            if not net or (wanted is not None and net not in wanted):
                continue
            at, size, drill = pad.GetPosition(), pad.GetSize(), pad.GetDrillSize()
            entry(net)['pads'].append(dict(
                id=pad.m_Uuid.AsString(), ref=footprint.GetReference(), pad=pad.GetNumber(), at=[at.x, at.y],
                size=[size.x, size.y], drill=max(drill.x, drill.y),
                layers=[i for i, l in enumerate(layers) if pad.IsOnLayer(l)],
            ))  # fmt: skip
            items.append(pad)
    for item in board.GetTracks():
        net = item.GetNetname()
        if not net or (wanted is not None and net not in wanted):
            continue
        items.append(item)
        if isinstance(item, pcb.PCB_VIA):
            at = item.GetPosition()
            entry(net)['vias'].append(dict(
                id=item.m_Uuid.AsString(), at=[at.x, at.y], drill=item.GetDrillValue(), diameter=item.GetWidth(),
                layers=[i for i, l in enumerate(layers) if item.IsOnLayer(l)],
            ))  # fmt: skip
        elif item.GetLayer() in layers:
            a, b = item.GetStart(), item.GetEnd()
            layer = layers.index(item.GetLayer())
            mid = ((a.x + b.x) / 2, (a.y + b.y) / 2)
            above, below, decided = covered.planes_at(layer, *mid)
            entry(net)['tracks'].append(dict(
                id=item.m_Uuid.AsString(), a=[a.x, a.y], b=[b.x, b.y], width=item.GetWidth(), layer=layer,
                arc=isinstance(item, pcb.PCB_ARC), planes=[above, below], decided=decided,
            ))  # fmt: skip
    for item in items:
        mine = item.m_Uuid.AsString()
        for other in [*connectivity.GetConnectedTracks(item), *connectivity.GetConnectedPads(item)]:
            theirs = other.m_Uuid.AsString()
            if other.GetNetCode() == item.GetNetCode() and mine < theirs:
                entry(item.GetNetname())['contacts'].append([mine, theirs])
    for zone in board.Zones():
        net = zone.GetNetname()
        if zone.GetIsRuleArea() or not net or (wanted is not None and net not in wanted):
            continue
        for index, layer in enumerate(layers):
            if not zone.IsOnLayer(layer) or not zone.HasFilledPolysForLayer(layer):
                continue
            fill = zone.GetFilledPolysList(layer)
            if not fill.OutlineCount():
                continue
            key = '%s:%d' % (zone.m_Uuid.AsString(), index)
            entry(net)['zones'].append(dict(id=key, name=zone.GetZoneName(), layer=index))
            for item in items:
                plain_track = isinstance(item, pcb.PCB_TRACK) and not isinstance(item, pcb.PCB_VIA)
                if item.GetNetname() != net or plain_track or not item.IsOnLayer(layer):
                    continue
                if _reaches_fill(zone, layer, fill, item):
                    entry(net)['contacts'].append([item.m_Uuid.AsString(), key])
    return dict(
        nets=out,
        layers=[l['name'] for l in design['layers']],
        copper_nm=[l['copper_thickness_nm'] for l in design['layers']],
        board_thickness_nm=design['rules']['board_thickness_nm'],
        reference=_reference_names(design),
    )


if __name__ == '__main__':
    if sys.argv[1:] == ['--serve']:
        serve()
    else:
        run(json.loads(Path(sys.argv[1]).read_text()))
