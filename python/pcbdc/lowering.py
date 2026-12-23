# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a placement and routing run derives from the compiled design, and the routines that turn it into
copper on a candidate: engine options, halos, cells, declared links, pairs, critical nets and package escapes.

The run (pcbdc.flow) calls these from its stages. Parts 1 to 6 are functions of the compiled design
dictionary (design.json) or the bundle directory holding it; options are returned for
`engine.options.set(**...)`, and nothing here reads or writes the environment. Parts 7 and 8 work on a
placed candidate; those that take `case` receive the run's pcbdc.flow.Case (candidate, design, recipe, the
latest checked row, route seed, stage directory).

    engine.options.set(**placement_options(bundle))           # cells and hard relative rules
    halos = declared_halos(bundle)                             # placement halos of declared fanouts
    engine.options.set(**routing_options(design, pairs=[]))    # vias per net, layer and area costs

Parts
  1. Placement: placement_options, placement_failure, declared_halos, corridor_halos, hard_fanout_halos,
     layout_strategies
  2. Cells: cell_slots, cell_copper, cell_exits, lay_cell_copper
  3. Routing: net_vias, routing_options, hard_width_options, light_pads, plan_grid_nm, fine_pitch_pads, pad_sides
  4. Pairs and critical nets: prepare_pair_routing, pair_plan
  5. Declared links and local connections: links, link_pairs, link_width_steps, route_links, local_connection_pairs
  6. Feedback rounds: scoped_rounds, power_boosts, scope_boosts; simulation feedback: sim_boosts, sim_state, sim_rank
  7. Placement trials on a candidate: place_joint, place_with_trials, scoped_placement_trials; then refine_rails
     (placement refined by the rail plan) and congestion_halos
  8. Links, critical nets and escapes on a candidate: lay_declared_links, lay_critical_nets, fanout_trial
  9. Bundle passes: free_module_pass, pin_swap_pass (a placement that decides the netlist a case routes)
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

from pcbdc import engine, pin_plan
from pcbdc.audits import light_pads as light_pads  # one rule for the planner and the checks
from pcbdc.check import export_kicad
from pcbdc.compiler import write_bundle
from pcbdc.project import canonical
from pcbdc.engine import open_database
from pcbdc.intent import placer_window
from pcbdc.stages import planner_summary, save

if TYPE_CHECKING:
    from ctypes import Array

    from pcbdc.board import Pose, Report
    from pcbdc.compiler import Design
    from pcbdc.engine import Candidate
    from pcbdc.flow import Case, Recipe

# A compiled design, or the bundle directory that holds its design.json.
DesignSource: TypeAlias = 'Design | Path | str'


def _design(design):
    return design if isinstance(design, dict) else json.loads((Path(design) / 'design.json').read_text())


def _intent(design):
    return json.loads(_design(design)['intent_json'])


# ---- Part 1: placement ----


def placement_options(design: DesignSource) -> dict[str, str]:
    """Engine options a placement of this design needs: its cells (Board.cell) and every declared
    relative_placement as a hard range on B's origin minus A's (intent.placer_window: a distance limit as the
    square inside its circle). Apply with engine.options.set(**...)."""
    intent = _intent(design)
    far = 10**12
    rules = []
    for item in intent.get('relative_placement', []):
        dx, dy = placer_window(item)  # a distance limit: the square inside its circle, so the saved check holds
        dx, dy = dx or (-far, far), dy or (-far, far)
        rules.append(f'{item["a"]}|{item["b"]}|{dx[0]}|{dx[1]}|{dy[0]}|{dy[1]}')
    cells = ';'.join(
        f'{cell["owner"]}|{ref}|{dx}|{dy}|{rot}'
        for cell in intent.get('cells', [])
        for ref, (dx, dy, rot) in cell['slots'].items()
    )
    return dict(cells=cells, relative=';'.join(rules))


def placement_failure(placed: Mapping[str, Any], design: Report | None = None, poses: Sequence[Any] = ()) -> str:
    """Why a placement is not legal, in words a person can act on, never empty: the placer's own failure, else the
    failures of its starts, else what is known (how many parts it placed, whether the final legality check after
    annealing refused a pose) with the parts whose courtyards overlap or leave the board at the poses it left."""
    if placed.get('failure'):
        return placed['failure']
    joint = placed.get('joint') or {}
    starts = joint.get('starts') or []
    said = sorted({s['failure'] for s in starts if not s.get('legal') and s.get('failure')})
    if said and not any(s.get('legal') for s in starts):
        return 'no start was legalized: ' + '; '.join(said)
    count = f'{placed.get("placed_components", "?")} of {placed.get("components", "?")} parts placed'
    if any(s.get('legal') for s in starts):
        head = (
            'a legal start was annealed and snapped to the grid, then the final legality check refused a pose '
            f'({count})'
        )
    elif starts:
        head = f'no start was legalized and the placer gave no reason ({count})'
    else:
        head = f'the placer gave no reason ({count}, status {placed.get("status")})'
    hints = _illegal_poses(design, poses) if design is not None and len(poses) else []
    return head + ('; at the poses left: ' + '; '.join(hints) if hints else '')


def _illegal_poses(design, poses, limit=6):
    """What the poses a placement left show (courtyard boxes, so a hint): parts leaving the board's bounding box
    and pairs whose courtyard boxes overlap on one side, apart from declared overlaps."""
    from pcbdc.intent import body, placed

    comps = design['components']
    boxes = [placed(body(c, design['pads']), p.x, p.y, p.angle_udeg / 1e6) for c, p in zip(comps, poses)]
    xs = [v['x'] for v in (design.get('outline') or {}).get('vertices', [])]
    ys = [v['y'] for v in (design.get('outline') or {}).get('vertices', [])]
    found = []
    if xs:
        for c, b in zip(comps, boxes):
            out = max(min(xs) - b[0], min(ys) - b[1], b[2] - max(xs), b[3] - max(ys))
            if out > 1000:
                found.append(f'{c["reference"]} leaves the board by {out / 1e6:.2f} mm')
    allowed = {frozenset((o['a'], o['b'])) for o in design.get('allowed_overlaps', [])}
    for i in range(len(comps)):
        for j in range(i + 1, len(comps)):
            a, b = boxes[i], boxes[j]
            depth = min(a[2] - b[0], b[2] - a[0], a[3] - b[1], b[3] - a[1])
            if depth > 1000 and poses[i].bottom == poses[j].bottom and frozenset((i, j)) not in allowed:
                found.append(f'{comps[i]["reference"]} and {comps[j]["reference"]} overlap by {depth / 1e6:.2f} mm')
    return found[:limit] + ([f'{len(found) - limit} more'] if len(found) > limit else [])


def fanout_halo_nm(
    fanout: Mapping[str, Any],
    rules: Mapping[str, Any],
    *,
    connect_nm: int = 300_000,
    courtyard_nm: int = 250_000,
    tail_nm: int = 600_000,
    fan_run_nm: int = 0,
) -> int:
    """Placement halo implied by a declared fanout: the reach of its outermost
    via ring beyond the pad field (ring-0 offset as in package_access
    declared_fanout, further rings, the via's own radius plus clearance and its
    connection tail) plus a small connection margin, less the courtyard margin
    the component already has. Rings 2 x 0.8 mm with 0.5 mm vias and 0.15 mm
    clearance give about 2.3 mm."""
    via, clearance = rules['via_diameter_nm'], rules['clearance_nm']
    ring0 = max(
        via / 2 + clearance + 50_000, rules.get('track_width_nm', 150_000) / 2 + clearance + 50_000 + fan_run_nm
    )
    reach = ring0 + (fanout['rings'] - 1) * fanout['ring_pitch_nm'] + via / 2 + clearance + tail_nm
    return int(round(reach + connect_nm - courtyard_nm))


def declared_halos(design: DesignSource, halos: Iterable[tuple[int, int]] = ()) -> list[tuple[int, int]]:
    """Placement halos from the board: every declared fanout enlarges its
    component's placement footprint by its implied reach (fanout_halo_nm), and
    placement_guidance escape_clearance ({reference: mm}) adds explicit ones.
    Merged with feedback halos by maximum."""
    design = _design(design)
    declared = json.loads(design['intent_json']).get('placement_guidance', {}).get('escape_clearance', {})
    refs = [c['reference'] for c in design['components']]
    merged = dict(halos)
    for reference, mm in declared.items():
        i = refs.index(reference)
        merged[i] = max(merged.get(i, 0), int(round(mm * 1e6)))
    for i, component in enumerate(design['components']):
        if component.get('fanout'):
            # Fan run as in package_access declared_fanout: 1.3 x the end pins' shift
            # (quad package assumed: a quarter of the pads per side at the smallest pad pitch).
            own = [
                design['pads'][p]['local']
                for p in range(component['first_pad'], component['first_pad'] + component['pad_count'])
            ]
            if max(sum(abs(q['y']) <= 1000 for q in own), sum(abs(q['x']) <= 1000 for q in own)) >= 4:
                continue  # single-row connector fanout (alternating sides): no package halo (v4c: a 3 mm hard halo left J_CTRL without a legal pose)
            pitch = min(
                (d for a in own for b in own if (d := ((a['x'] - b['x']) ** 2 + (a['y'] - b['y']) ** 2) ** 0.5) > 1000),
                default=0,
            )
            side = max(1, component['pad_count'] // 4)
            run = (
                1.3 * max(0, (side - 1) * (component['fanout'].get('fan_pitch_nm', 0) - pitch) / 2)
                if component['fanout'].get('fan_pitch_nm')
                else 0
            )
            merged[i] = max(
                merged.get(i, 0), min(3_000_000, fanout_halo_nm(component['fanout'], design['rules'], fan_run_nm=run))
            )  # native halo limit 3 mm
    return sorted(merged.items())


def corridor_halos(design: DesignSource, light: Collection[int] = ()) -> list[tuple[int, int]]:
    """Placement halos that leave room for a power trunk beside a part: every part with a pad on a power net
    (preferred width above width; pads in `light` do not count) keeps the net's preferred width plus two
    clearances from unrelated parts, pad to pad. A halo is a courtyard gap, so the part's own courtyard margin
    (pad extent to courtyard, the smallest side) is taken off on both sides. The placer does not apply halos
    between a part and its owner, siblings or cell, so decoupling partners and cell members stay close.
    Returns [(component, nm)]."""
    design = _design(design)
    nets, light = design['nets'], set(light)
    halos = []
    for i, component in enumerate(design['components']):
        pads = range(component['first_pad'], component['first_pad'] + component['pad_count'])
        gap = max(
            (
                nets[n]['preferred_width_nm'] + 2 * nets[n]['clearance_nm']
                for p in pads
                if p not in light
                and (n := design['pads'][p]['net']) >= 0
                and nets[n].get('preferred_width_nm', 0) > nets[n].get('width_nm', 0)
            ),
            default=0,
        )
        if not gap:
            continue
        corners = [v for polygon in component['courtyard'] for v in polygon['vertices']]
        own = [design['pads'][p] for p in pads]
        margin = max(0, min(
            min(q['local']['x'] - q['size']['x'] / 2 for q in own) - min(v['x'] for v in corners),
            min(q['local']['y'] - q['size']['y'] / 2 for q in own) - min(v['y'] for v in corners),
            max(v['x'] for v in corners) - max(q['local']['x'] + q['size']['x'] / 2 for q in own),
            max(v['y'] for v in corners) - max(q['local']['y'] + q['size']['y'] / 2 for q in own),
        ))  # fmt: skip
        halos.append((i, min(3_000_000, round(gap - 2 * margin))))
    return [h for h in halos if h[1] > 0]


def hard_fanout_halos(design: DesignSource) -> list[tuple[int, int]]:
    """[(component, nm)]: a declared fanout owns its ring zone, so its halo is a hard clearance (the soft halo
    let a coupling capacitor sit 1.2 mm under a codec's pins and dead-end their stubs)."""
    design = _design(design)
    halos = dict(declared_halos(design))
    return [(i, halos[i]) for i, c in enumerate(design['components']) if c.get('fanout') and halos.get(i)]


def layout_strategies(design: DesignSource, kind: str | None = None) -> list[Report]:
    """Declared Board.layout_strategy rows (all, or those of one kind), each with its parts as component
    indices ('components') beside their references ('parts')."""
    design = _design(design)
    index = {c['reference']: i for i, c in enumerate(design['components'])}
    return [
        dict(s, components=sorted(index[r] for r in s['parts'] if r in index))
        for s in _intent(design).get('layout_strategies', [])
        if kind is None or s['kind'] == kind
    ]


# ---- Part 2: cells ----


def _in_board(pose, point):
    """Owner frame to board (KiCad rotation sense, as exported)."""
    t = math.radians(pose.angle_udeg / 1e6)
    return pose.x + point[0] * math.cos(t) + point[1] * math.sin(t), pose.y - point[0] * math.sin(t) + point[
        1
    ] * math.cos(t)


def cell_slots(design: DesignSource, poses: Array[engine.Pose]) -> list[tuple[str, str, float]]:
    """Cell members that are not at their declared slot: [(owner, ref, off_mm)]. The placer names what
    blocked a slot (joint.cells.refusals); this is the same fact measured on the placed board. The cell's
    copper is still laid at the declared place, so a displaced member loses its connections."""
    design = _design(design)
    refs = [c['reference'] for c in design['components']]
    off = []
    for cell in _intent(design).get('cells', []):
        pose = poses[refs.index(cell['owner'])]
        for ref, (dx, dy, _) in cell['slots'].items():
            x, y = _in_board(pose, (dx, dy))
            at = poses[refs.index(ref)]
            miss = math.hypot(at.x - x, at.y - y) / 1e6
            if miss > 0.05:
                off.append((cell['owner'], ref, round(miss, 2)))
    return off


GENERIC_BLOCKER = 'board edge, cutout, exclusion or pad clearance'  # the placer's words when no part blocked a slot


def explain_refusals(design: DesignSource, poses: Array[engine.Pose], refusals: Iterable[str]) -> list[str]:
    """The placer's cell refusals ('C1 @ U1: board edge, cutout, exclusion or pad clearance') with the obstacle
    named where the placed board shows it: how far the member's courtyard at its slot leaves the board, which
    cutout or part keep-out it enters (with its reason) and how deep. A refusal with no such obstacle stays as the
    placer said it, marked as pad clearance or a keep-out of a part placed later."""
    design = _design(design)
    return [_explained(design, poses, text) for text in refusals]


def _explained(design, poses, text):
    head, _, blocker = text.partition(': ')
    ref, _, owner = head.partition(' @ ')
    refs = [c['reference'] for c in design['components']]
    cell = next((c for c in _intent(design).get('cells', []) if c['owner'] == owner and ref in c['slots']), None)
    if blocker != GENERIC_BLOCKER or cell is None or ref not in refs:
        return text
    from pcbdc.intent import body, placed

    dx, dy, rot = cell['slots'][ref]
    local = placed(body(design['components'][refs.index(ref)], design['pads']), dx, dy, rot)  # owner frame
    pose = poses[refs.index(owner)]
    corners = [_in_board(pose, (x, y)) for x in (local[0], local[2]) for y in (local[1], local[3])]
    world = (min(p[0] for p in corners), min(p[1] for p in corners), max(p[0] for p in corners),
             max(p[1] for p in corners))  # fmt: skip
    found = []
    edge = _bounds(design['outline'])
    out = max(edge[0] - world[0], edge[1] - world[1], world[2] - edge[2], world[3] - edge[3])
    if out > 0:
        found.append(f'its courtyard at the slot leaves the board by {out / 1e6:.2f} mm')
    for hole in design.get('cutouts', []):
        depth = _depth(world, _bounds(hole))
        if depth > 0:
            found.append(f'it enters a board cutout by {depth / 1e6:.2f} mm')
    for item in design['exclusions']:
        if item['kind'] != 'component':
            continue
        anchor = item['anchor']
        box = _bounds(item['polygon'])
        if anchor == refs.index(owner):
            depth, frame = _depth(local, box), 'its owner'
        elif anchor < 0:
            depth, frame = _depth(world, box), 'the board'
        else:
            continue  # another part's keep-out moves with that part; its pose is not known here
        if depth > 0:
            found.append(f'it lies {depth / 1e6:.2f} mm inside the part keep-out "{item.get("reason") or ""}" '
                         f'(anchored to {frame})')  # fmt: skip
    if not found:
        return (
            f'{head}: pad clearance, or the keep-out of a part placed after it (no edge, cutout or fixed keep-out '
            'meets its courtyard at the slot)'
        )
    return f'{head}: ' + '; '.join(found)


def _bounds(poly):
    xs = [v['x'] for v in poly['vertices']]
    ys = [v['y'] for v in poly['vertices']]
    return min(xs), min(ys), max(xs), max(ys)


def _depth(a, b):
    """How far two boxes overlap, along the axis where they overlap least (0 when apart)."""
    return max(0, min(a[2] - b[0], b[2] - a[0], a[3] - b[1], b[3] - a[1]))


def cell_copper(design: DesignSource, poses: Array[engine.Pose]) -> str:
    """The cells' declared tracks and vias at the placed owner poses, in the engine's authored-copper form."""
    design = _design(design)
    refs = [c['reference'] for c in design['components']]
    items = []
    for cell in _intent(design).get('cells', []):
        pose = poses[refs.index(cell['owner'])]
        place = lambda p: tuple(round(v) for v in _in_board(pose, p))
        for track in cell.get('tracks', []):
            points = [place(p) for p in track['points']]
            for a, b in zip(points, points[1:]):
                items.append(f'{track["net"]}|{track["layer"]}|{track["width_nm"]}|{a[0]}|{a[1]}|{b[0]}|{b[1]}')
        for via in cell.get('vias', []):
            x, y = place(via['at'])
            items.append(f'{via["net"]}|via|{via["diameter_nm"]}|{x}|{y}|{via["drill_nm"]}')
    return ';'.join(items)


def cell_exits(design: DesignSource, pads: Array[engine.Point]) -> str:
    """Declared cell exits (Board.cell(exits=)) at their placed pad positions, as the net_exit engine option."""
    design = _design(design)
    wanted = {pin for cell in _intent(design).get('cells', []) for pin in cell.get('exits', [])}
    return ';'.join(
        f'{design["nets"][pad["net"]]["name"]}|{pads[i].x}|{pads[i].y}'
        for i, pad in enumerate(design['pads'])
        if design['components'][pad['component']]['reference'] + '.' + pad['number'] in wanted
    )


def lay_cell_copper(candidate: Candidate, design: DesignSource, *, seed: int = 0, fresh: bool = False) -> Report | None:
    """Lay the cells' declared copper on a placed, still unrouted candidate, before any routing: the cells'
    connections exist first and the router works around them. Sets the cell exits for the stages that
    follow. `fresh` drops what was laid before, for a candidate whose parts have moved since: the engine keeps the
    copper of the nets no moved part touches, and laying the cells again must start from none.
    Returns {status, authored, authored_refused}, or None when the design declares no cell copper."""
    design = _design(design)
    engine.options.set(net_exit=cell_exits(design, candidate.pads()))
    authored = cell_copper(design, candidate.poses())
    if not authored:
        return None
    candidate.route(seconds=1, predicates=1, seed=seed, fresh=fresh)
    with engine.options.scoped(author_copper=authored, author_only=True):
        report = candidate.polish_copper()
    return {k: v for k, v in report.items() if k in ('status', 'authored', 'authored_refused')}


# ---- Part 3: routing ----


def net_vias(design: Design) -> list[tuple[str, int, int, float]]:
    """Per-net via size from the board's via_current_table and each net's peak branch current in the
    declared power tree (all trees, all modes; a converter's output counts as a branch into its net): [(net name, diameter_nm, drill_nm, peak_a)]."""
    intent = json.loads(design['intent_json'])
    rows = (intent.get('via_current_table') or {}).get('rows') or []
    if not rows:
        return []
    from pcbdc.physical import mode_flows, power_forests, storage_sinks

    (_, forest), _ = power_forests(design)
    sinks = storage_sinks(forest)
    net_of = {}
    for pad in design['pads']:
        if pad['net'] >= 0:
            net_of[(design['components'][pad['component']]['reference'], pad['number'])] = design['nets'][pad['net']][
                'name'
            ]
    peak = {}
    for tree_name, tree in forest['trees'].items():
        pins = {n['id']: (n['pin']['ref'], n['pin']['pin']) for n in tree['nodes'] if n.get('pin')}
        for mode in sorted({m for n in tree['nodes'] for m in (n.get('loads') or {})}):
            currents = mode_flows(tree, mode, sinks.get(tree_name))[3]
            # A converter output feeds its whole output current into its net (the trunk at a boost's VOUT
            # carries the sum of the star branches), as the ampacity audit bounds it; count it too.
            for branch in tree['branches']:
                if branch.get('kind') not in (None, 'wire', 'converter'):
                    continue
                net = net_of.get(pins.get(branch['to']))
                if net:
                    peak[net] = max(peak.get(net, 0), currents.get(branch['to'], 0))
    chosen = []
    for net, amps in sorted(peak.items()):
        match = [r for r in rows if amps >= r['from_a']]
        if match:
            chosen.append((net, match[-1]['diameter_nm'], match[-1]['drill_nm'], round(amps, 3)))
    return chosen


def routing_options(
    design: DesignSource, *, pairs: Sequence[tuple[str, str, int, int]] = (), defer_partners: bool = False
) -> Report:
    """Engine options a routing run of this design needs: via size per net (via_current_table and the power
    tree's peak currents), the layer costs and guarded areas the compiler derived, and the pairs routed as fat
    traces: [(a, b, width_nm, gap_nm)]; defer_partners holds each b back until its a has been split."""
    design = _design(design)
    intent = _intent(design)
    return dict(
        net_vias=';'.join(f'{net}|{diameter}|{drill}' for net, diameter, drill, _ in net_vias(design)),
        pairs=';'.join(f'{a}|{b}|{w}|{g}' for a, b, w, g in pairs),
        pair_defer=','.join(b for _, b, _, _ in pairs) if defer_partners else '',
        pair_split_off=None,
        net_layer_cost=';'.join(
            f'{net}|{layer}|{pct}'
            for net, costs in intent.get('layer_costs', {}).items()
            for layer, pct in costs.items()
        ),
        area_cost=';'.join(
            f'{a["layer"]}|{"|".join(str(v) for v in a["box_nm"])}|{a["pct"]}|{a["net"]}'
            for a in intent.get('area_costs', [])
        ),
    )


def hard_width_options(design: DesignSource, floor_pct: float) -> tuple[Report, list[str]]:
    """Hard power widths for a run: the nets with a declared power_width rule (not every net with a preferred
    width) keep at least floor_pct of their preferred width. Returns (engine options, the net names)."""
    names = sorted({item['net'] for item in _intent(design).get('power_widths', [])})
    return dict(plan_power_widths=2, hard_width_nets=','.join(names), hard_width_floor_pct=int(floor_pct)), names


def plan_grid_nm(choice: str, design: DesignSource) -> int:
    """Pitch of the negotiated plan in nm: an explicit choice in um ('50', '100', '200'), or 'auto' = 50 um when
    any part with twenty or more pads has a pad pitch under 0.5 mm, else 100 um (a 12-pin 0.4 mm QFN does not
    justify four times the planning work on a 100 mm board)."""
    if choice != 'auto':
        return int(choice) * 1000
    design = _design(design)
    for c in design['components']:
        if c['pad_count'] < 20:
            continue
        pitch = _pad_pitch(design['pads'][c['first_pad'] : c['first_pad'] + c['pad_count']])
        if pitch is not None and pitch < 500_000:
            return 50_000
    return 100_000


def _pad_pitch(pads):
    """Smallest distance between two pad centres of one part (above 1 um), or None."""
    points = [(p['local']['x'], p['local']['y']) for p in pads]
    best = None
    for i, (x, y) in enumerate(points):
        for u, v in points[i + 1 :]:
            d = ((x - u) ** 2 + (y - v) ** 2) ** 0.5
            if d > 1000 and (best is None or d < best):
                best = d
    return best


def fine_pitch_pads(design: DesignSource, limit_nm: int = 500_000, max_pads: int | None = None) -> list:
    """Connected signal pads of parts with eight or more pads (at most max_pads) whose pad pitch is at most
    limit_nm (0.5 mm FFC/FPC rows included): the pads that get their escapes before the plan.

    Power pins (preferred width 0.5 mm or more) are left out: an escape is a short stub and one small via, and
    the whole branch current would cross it. They connect on the pad layer to their own copper."""
    design = _design(design)
    pads = []
    for c in design['components']:
        if c['pad_count'] < 8 or (max_pads and c['pad_count'] > max_pads):
            continue
        own = range(c['first_pad'], c['first_pad'] + c['pad_count'])
        pitch = _pad_pitch([design['pads'][i] for i in own])
        if pitch is not None and pitch <= limit_nm:
            pads.extend(
                i
                for i in own
                if design['pads'][i]['net'] >= 0
                and (design['nets'][design['pads'][i]['net']].get('preferred_width_nm') or 0) < 500_000
            )
    return pads


def pad_sides(design: DesignSource, pads: Iterable[int]) -> dict:
    """Pads grouped by (component, package side); the side is the dominant axis of the pad's local position,
    and pads near the centre (exposed pads) form their own 'centre' group."""
    design = _design(design)
    groups = {}
    for i in pads:
        p = design['pads'][i]
        x, y = p['local']['x'], p['local']['y']
        if max(abs(x), abs(y)) < 500_000:
            side = 'centre'
        elif abs(x) >= abs(y):
            side = '+x' if x > 0 else '-x'
        else:
            side = '+y' if y > 0 else '-y'
        groups.setdefault((p['component'], side), []).append(i)
    return groups


# ---- Part 4: pairs and critical nets ----


def prepare_pair_routing(data: Design, enabled: bool) -> Design:
    """Reserve the width of each declared pair on its first net, for the fat-trace method.

    The board declares individual track widths. Pair routing lays one envelope (2w + gap) for net A and later
    splits it into the two tracks, so net A's preferred width becomes the envelope. Pins, minimum widths,
    purchasing and all acceptance limits stay as declared. Used as a compile transform; returns `data`."""
    if not enabled:
        return data
    from pcbdc.project import canonical

    nets = {net['name']: net for net in data['nets']}
    for pair in json.loads(data['intent_json']).get('diff_pairs', []):
        a, b = nets[pair['a']], nets[pair['b']]
        if a['width_nm'] != b['width_nm']:
            raise ValueError('Pair envelope requires equal individual widths: ' + pair['a'])
        envelope = a['width_nm'] + b['width_nm'] + pair['gap_nm'] + 10_000
        a['preferred_width_nm'] = max(a['preferred_width_nm'], envelope)
    data['semantic_hash'] = ''
    data['semantic_hash'] = hashlib.sha256(canonical(data).encode()).hexdigest()
    return data


def pair_plan(
    design: DesignSource, *, pairs: bool, critical_first: bool
) -> tuple[list[tuple[str, str, int, int]], dict[str, tuple[float, float]], list[str]]:
    """What the pair and critical-net stages route: (split pairs [(a, b, width_nm, gap_nm)], pair limits
    {a: (max uncoupled mm, max skew mm)}, critical single nets).

    Pairs are split when the run routes pairs or critical nets first. Critical single nets are the nets of
    reference-continuity requirements that are not in a pair (only with critical_first); a net with a pin on a
    part with a declared fanout waits for the fanout stage instead, since its pad has no way out before."""
    design = _design(design)
    intent = _intent(design)
    split = []
    if pairs or critical_first:
        widths = {n['name']: n['width_nm'] for n in design['nets']}
        split = [(p['a'], p['b'], widths[p['a']], p['gap_nm']) for p in intent.get('diff_pairs', [])]
    limits = {p['a']: (p['max_uncoupled_nm'] / 1e6, p['max_skew_nm'] / 1e6) for p in intent.get('diff_pairs', [])}
    singles = []
    if critical_first:
        paired = {n for a, b, _, _ in split for n in (a, b)}
        singles = list(
            dict.fromkeys(n for item in intent.get('reference_continuity', []) for n in item['nets'] if n not in paired)
        )
    fanout_nets = {
        design['nets'][pad['net']]['name']
        for pad in design['pads']
        if pad.get('net', -1) >= 0 and design['components'][pad['component']].get('fanout')
    }
    return split, limits, [n for n in singles if n not in fanout_nets]


# ---- Part 5: declared links and local connections ----


# A declared link is laid at the full preferred width of its net. Only a link that does not fit is tried
# again, at the run's own hard-width floor, and never below this share: at 75 % the 1.2 mm system trunk sat
# exactly on its ampacity limit (FM2350 core_v3, 1.98 A).
LINK_WIDTH_MIN_PCT = 80


def links(design: DesignSource) -> list[Report]:
    """Declared links (Board.link): [{id, a, b, layer, reason}]."""
    return _intent(design).get('links', [])


def link_pairs(design: DesignSource, pads: Array[engine.Point]) -> list[tuple[int, int]]:
    """One (pad a, pad b) per declared link: the nearest pair among the pads of the two pins."""
    design = _design(design)
    pins = {}
    for i, pad in enumerate(design['pads']):
        pins.setdefault(design['components'][pad['component']]['reference'] + '.' + pad['number'], []).append(i)
    return [
        min(
            ((a, b) for a in pins[link['a']] for b in pins[link['b']]),
            key=lambda pair: (pads[pair[0]].x - pads[pair[1]].x) ** 2 + (pads[pair[0]].y - pads[pair[1]].y) ** 2,
        )
        for link in links(design)
    ]


def link_width_steps() -> list[int | None]:
    """Shares of the preferred width at which declared links are tried, in order. Full width first; then,
    for the links still open, the run's hard-width floor if that is lower, but never below
    LINK_WIDTH_MIN_PCT. A run that asks for 100 % gets no narrower link: one that does not fit stays open
    for the main router under the full width policy. Without hard widths there is one attempt, at the
    router's ordinary width rules ([None])."""
    floor = engine.options.get('hard_width_floor_pct')
    if floor is None:
        return [None]
    steps = [100]
    if max(int(floor), LINK_WIDTH_MIN_PCT) < 100:
        steps.append(max(int(floor), LINK_WIDTH_MIN_PCT))
    return steps


def route_links(
    candidate: Candidate,
    pairs: Iterable[Sequence[int]],
    layer: str,
    *,
    width_pct: int | None = None,
    physical_digest: str,
    seed: int = 0,
    seconds: float = 60,
) -> Report:
    """Route declared links on their one layer, without a via, at width_pct of the preferred width (None: the
    router's ordinary width rules). A link on another layer than its pads is not necked under them."""
    scope = dict(route_layer=layer, neck_pad_layers=True)
    if width_pct is not None:
        scope['hard_width_floor_pct'] = int(width_pct)
    with engine.options.scoped(**scope):
        return candidate.repair_links(
            list(pairs),
            physical_digest=physical_digest,
            seconds=seconds,
            expansions=4_000_000,
            predicates=40_000_000,
            grid_nm=100_000,
            seed=seed,
        )


def local_connection_pairs(
    design: DesignSource, pads: Array[engine.Point]
) -> tuple[list[tuple[int, int]], list[Report]]:
    """Achieved same-net pin-proximity pairs as routing goals: ([(pad a, pad b)], [skipped {id, reason}]).
    A pair is kept only when both pins share an electrical net and the placement met its distance target."""
    design = _design(design)
    pins = {}
    for i, pad in enumerate(design['pads']):
        ref = design['components'][pad['component']]['reference']
        pins.setdefault(ref + '.' + pad['number'], []).append(i)
    pairs, skipped = [], []
    for item in _intent(design).get('pin_proximity', []):
        a, b = min(
            ((a, b) for a in pins[item['a']] for b in pins[item['b']]),
            key=lambda pair: (pads[pair[0]].x - pads[pair[1]].x) ** 2 + (pads[pair[0]].y - pads[pair[1]].y) ** 2,
        )
        distance = ((pads[a].x - pads[b].x) ** 2 + (pads[a].y - pads[b].y) ** 2) ** 0.5
        if design['pads'][a]['net'] < 0 or design['pads'][a]['net'] != design['pads'][b]['net']:
            skipped.append(dict(id=item['id'], reason='not a shared electrical net'))
            continue
        if distance > item['maximum_nm']:
            skipped.append(dict(id=item['id'], reason='locality target not achieved'))
            continue
        if (a, b) not in pairs:
            pairs.append((a, b))
    return pairs, skipped


# ---- Part 6: feedback rounds ----


def scoped_rounds(
    design: DesignSource, kind: str, key: str, requested: int | None
) -> tuple[int, set[int] | None, set[str] | None]:
    """Rounds of a feedback strategy and its scope: (rounds, component indices or None, net names or None).

    A requested count (from the recipe) applies to the whole board (scope None). Otherwise the declared
    strategies of this kind give the largest value of params[key] over the union of their scopes; a
    declaration with an empty scope means the whole board."""
    declared = layout_strategies(design, kind)
    if requested or not declared:
        return requested, None, None
    rounds = max(s['params'][key] for s in declared)
    if any(not s['components'] and not s.get('nets') for s in declared):
        return rounds, None, None
    return rounds, {i for s in declared for i in s['components']}, {n for s in declared for n in s.get('nets', [])}


def power_boosts(
    design: Design, check: Mapping[str, Any], previous: Iterable[tuple[int, int, float]] = ()
) -> list[tuple[int, int, float]]:
    """Placement pulls from checked power drops: [(pad a, pad b, factor)].

    A leg whose checked drop bound is 50 mV or more gets its pull multiplied by 1 + drop / 100 mV (at most 3x
    per round); an open leg carrying 0.3 A or more gets 2x. Factors compound across rounds up to 1000x. Large
    boosts on many legs make a board less routable, hence the small steps."""
    refs = [c['reference'] for c in design['components']]
    pads = {(refs[p['component']], p['number']): i for i, p in enumerate(design['pads'])}
    score = {}
    for item in check['connectivity'].get('power', {}).get('cases', []):
        for branch in item['branches']:
            if branch['status'] == 'no-explicit-path':
                carried = max(branch.get('downstream_a') or 0, branch.get('current_bound_a') or 0)
                value = 0.1 if carried >= 0.3 else 0
            else:
                value = branch.get('drop_bound_v') or 0
            score[branch['branch']] = max(score.get(branch['branch'], 0), value)
    boosts = {(a, b): f for a, b, f in previous}
    for name, value in score.items():
        if value < 0.05:
            continue
        a, z = (tuple(x.rsplit('.', 1)) for x in name.split('->'))
        if a[0] == z[0] or a not in pads or z not in pads:
            continue
        key = (pads[a], pads[z])
        boosts[key] = min(1000.0, boosts.get(key, 1.0) * min(3.0, 1 + value / 0.1))
    return [(a, b, f) for (a, b), f in sorted(boosts.items())]


def scope_boosts(
    design: Design,
    boosts: list[tuple[int, int, float]],
    components: Collection[int] | None,
    nets: Collection[str] | None,
) -> list[tuple[int, int, float]]:
    """The power-feedback boosts on scoped legs: a leg with a pad on a scoped part or a scoped net."""
    if components is None:
        return boosts

    def inside(pad):
        p = design['pads'][pad]
        return p['component'] in components or (p['net'] >= 0 and design['nets'][p['net']]['name'] in nets)

    return [(a, b, f) for a, b, f in boosts if inside(a) or inside(b)]


# Simulation feedback (flow.sim_rounds). The layout stage attributes each wanting Hard layout row to its copper
# (pcbdc.sim.feedback.attribute); here that attribution, plain data in the case report, becomes placement pulls.
# Only a branch the attribution says to shorten ('bring the parts closer') between pads of two parts can be
# expressed with the engine's placement channel; widths per branch, layer choices and extra vias cannot, and stay
# proposals, and so does a branch with less than SIM_SHARE of the shortfall. A pull grows by 1 + SIM_PULL x share per round (at most SIM_PULL + 1), compounding up to 1000x like
# the power boosts. A declared pin distance between the two pins is never changed: its target is compiled into
# the bundle, and its hard maximum is the author's.

SIM_PULL = 3.0
SIM_SHARE = 0.1  # a branch with a smaller share of the shortfall drives no pull


def sim_wanting(row: Mapping[str, Any], threshold: float) -> bool:
    """Whether a layout row wants a round: it does not pass, or keeps less than `threshold` of its limit."""
    fraction = ((row.get('evidence') or {}).get('slack') or {}).get('fraction')
    return row['status'] != 'pass' or (threshold > 0 and fraction is not None and fraction < threshold)


def sim_state(case: Mapping[str, Any], threshold: float) -> Report:
    """{rows [{id, status, margin, fraction}], wanting [ids]} of the Hard layout rows of a pass."""
    rows = [r for r in (case.get('layout_simulation') or {}).get('rows', []) if r.get('cls') == 'hard']
    found = [dict(id=r['id'], status=r['status'], **{k: ((r.get('evidence') or {}).get('slack') or {}).get(k)
                                                     for k in ('margin', 'fraction', 'unit')}) for r in rows]  # fmt: skip
    return dict(rows=found, wanting=[r['id'] for r in rows if sim_wanting(r, threshold)])


def sim_rank(case: Mapping[str, Any]) -> tuple:
    """Order of simulation-feedback passes: a checked result, then fewest opens, then fewest Hard layout rows that
    do not pass, then the largest smallest slack fraction."""
    if 'retained' not in case:
        return (1, 0, 0, 0.0)
    rows = sim_state(case, 0.0)['rows']
    failing = sum(r['status'] != 'pass' for r in rows)
    least = min((r['fraction'] for r in rows if r['fraction'] is not None), default=0.0)
    return (0, case.get('opens') or 0, failing, -least)


def sim_boosts(
    design: Design, attributions: Iterable[Mapping[str, Any]], previous: Iterable[Sequence[Any]] = ()
) -> Report:
    """Placement pulls from attributed layout rows: {boosts [(pad a, pad b, factor)], found, changed, skipped}.
    found: one line per attributed branch; changed: the pulls made stronger; skipped: what may not drive a round
    automatically, with the reason (unreviewed models, estimated copper, an action without an engine channel)."""
    refs = [c['reference'] for c in design['components']]
    pads = {f'{refs[p["component"]]}.{p["number"]}': i for i, p in enumerate(design['pads'])}
    declared = {frozenset((d['a'], d['b'])): d for d in _intent(design).get('pin_proximity', [])}
    boosts = {(int(a), int(b)): float(f) for a, b, f in previous}
    found, changed, skipped = [], [], []
    for a in attributions:
        if a.get('unverified'):
            skipped.append(dict(row=a['id'], reason=f'no attribution: {a["unverified"]}'))
            continue
        found += [f'{a["id"]}: {line}' for line in a.get('lines', [])[1:]]
        if not a.get('reviewed'):
            skipped.append(dict(row=a['id'], reason=f'rests on models not reviewed: {a.get("not_reviewed", "")}'))
            continue
        for b in a.get('branches', []):
            reason = _sim_refusal(b, pads)
            if reason:
                skipped.append(dict(row=a['id'], branch=b.get('words', ''), reason=reason))
                continue
            one, two = (pads[p] for p in b['pull'])
            key = (one, two) if (one, two) in boosts or (two, one) not in boosts else (two, one)
            factor = min(1000.0, boosts.get(key, 1.0) * (1 + SIM_PULL * min(b['share'], 1.0)))
            boosts[key] = factor
            pair = declared.get(frozenset(b['pull']))
            changed.append(dict(row=a['id'], pull=list(b['pull']), factor=round(factor, 3), share=round(b['share'], 3),
                                declared=pair and dict(id=pair['id'], maximum_mm=pair['maximum_nm'] / 1e6,
                                                       kept='the declared distance is not changed')))  # fmt: skip
    return dict(boosts=[(a, b, f) for (a, b), f in sorted(boosts.items())], found=found, changed=changed,
                skipped=skipped)  # fmt: skip


def _sim_refusal(branch, pads):
    """Why an attributed branch may not drive a round, or ''."""
    if branch.get('action') != 'bring the parts closer':
        return f'{branch.get("action")}: no engine channel can do this in a run; it stays a proposal'
    if branch.get('share', 0) < SIM_SHARE:
        return f'its share {branch.get("share", 0):.0%} is below {SIM_SHARE:.0%}: too small to pull for'
    if branch.get('estimate'):
        return 'its inductance is an estimate (no plane, or a via), not an extracted line parameter'
    if any(p not in pads for p in branch.get('pull', [])):
        return f'pads {branch.get("pull")} are not in the compiled design'
    return ''


def sim_round_text(record: Mapping[str, Any]) -> str:
    """One line for a simulation-feedback round: what changed, the slack before and after, whether it was kept."""

    def worst(rows):
        fractions = [r['fraction'] for r in rows or [] if r.get('fraction') is not None]
        failing = sum(r['status'] != 'pass' for r in rows or [])
        return f'{failing} failing, least slack {min(fractions) * 100:.0f} %' if fractions else f'{failing} failing'

    pulls = ', '.join(f'{"-".join(c["pull"])} x{c["factor"]:g}' for c in record['changed']) or 'none'
    if 'slack_after' not in record:
        return f'{record.get("status", "skipped")} ({worst(record["slack_before"])})'
    kept = 'kept' if record.get('kept') else 'not kept'
    return f'pulls {pulls}; before {worst(record["slack_before"])}, after {worst(record["slack_after"])}; {kept}'


# ---- Part 7: placement trials on a candidate ----


def place_joint(
    candidate: Candidate,
    recipe: Recipe,
    *,
    seed: int,
    halos: engine.Halos,
    hard_halos: engine.Halos,
    boosts: Iterable[tuple[int, int, float]] = (),
) -> Report:
    """The run's joint placement call with the recipe's placer settings: 3M annealing moves bound the search,
    120 s is only an overload fallback; four starts on boards with more than 100 parts, else two. The recipe's
    budget_scale 'placement' scales both."""
    parts = len(candidate.database.design['components'])
    scale = recipe.budget_scale.get('placement', 1)
    return candidate.place_joint(
        seconds=min(3600, 120 * scale),
        seed=seed,
        starts=4 if parts > 100 else 2,
        moves=round(3_000_000 * scale),
        boosts=boosts,
        escape_scale_pct=recipe.escape_scale_pct,
        halos=halos,
        hard_halos=hard_halos,
        inflation_pct=recipe.inflation_pct,
        route_demand=recipe.route_demand,
        bin_density=recipe.bin_density,
        bin_target=recipe.bin_target,
    )


def hard_clearances(recipe: Recipe, bundle: DesignSource) -> list[tuple[int, int]]:
    """Hard placement clearances of a run: the ring zones of declared fanouts when the recipe asks for them."""
    return hard_fanout_halos(bundle) if recipe.hard_fanout_halo else []


def plan_cost(report: Mapping[str, Any]) -> int:
    """Cost of a trial plan: conflicting resources plus ten per unplanned connection."""
    return (report.get('conflicting_centerline_resources') or 0) + 10 * (report.get('unplanned_connections') or 0)


def place_with_trials(
    recipe: Recipe,
    library: Path | None,
    policy: Report,
    bundle: Path,
    seed: int,
    directory: Path,
    trials: int,
    refs: Iterable[str] = (),
) -> tuple[Report, list[Report]]:
    """Place with `trials` sub-seeds, run a quick negotiated trial plan on each and return (best row, rows): the
    sub-seed whose plan is cheapest. The placer's own score does not tell a routable layout from a bad one.
    The poses of `refs` are recorded in each row (a free-module pass rebuilds the board with them)."""
    engine.options.set(**placement_options(bundle))
    design = json.loads((Path(bundle) / 'design.json').read_text())
    rows = []
    for t in range(max(1, trials)):
        place_seed = seed + 1_000_003 * t
        with open_database(bundle, native_library=library) as db, db.candidate() as c:
            started = time.perf_counter()
            placed = place_joint(
                c, recipe, seed=place_seed, halos=declared_halos(bundle), hard_halos=hard_clearances(recipe, bundle)
            )
            failure = '' if placed.get('status') == 'native-legalized' else placement_failure(placed)
            row = dict(trial=t, place_seed=place_seed, status=placed.get('status'), failure=failure)
            row['cost'] = None
            if placed.get('status') == 'native-legalized' and trials > 1:
                c.route(seconds=1, predicates=1, seed=seed)
                cache = Path(directory) / f'trial-{t}'
                cache.mkdir(parents=True, exist_ok=True)
                with c.fork() as fork:
                    plan = fork.global_plan(
                        **dict(
                            policy['global'],
                            planner='mst-realize',
                            grid_nm=plan_grid_nm(recipe.global_grid_um, bundle),
                            seed=seed,
                            diagnostics='summary',
                        ),
                        cache_directory=cache,
                    )
                row.update(
                    conflicts=plan.get('conflicting_centerline_resources'),
                    unplanned=plan.get('unplanned_connections'),
                    cost=plan_cost(plan),
                )
            if placed.get('status') == 'native-legalized':
                poses = c.poses()
                row['poses'] = {
                    comp['reference']: [
                        round(poses[i].x / 1e6, 3),
                        round(poses[i].y / 1e6, 3),
                        poses[i].angle_udeg // 1_000_000,
                    ]
                    for i, comp in enumerate(design['components'])
                    if comp['reference'] in refs
                }
            row['seconds'] = round(time.perf_counter() - started, 1)
            rows.append(row)
    legal = [r for r in rows if r['status'] == 'native-legalized']
    if not legal:
        raise ValueError('Placement failed on every trial: ' + '; '.join(r['failure'] for r in rows))
    best = min(legal, key=lambda r: (r['cost'] if r['cost'] is not None else 0, r['trial']))
    return best, rows


def scoped_placement_trials(case: Case, declared: Sequence[Mapping[str, Any]]) -> list[Report]:
    """Placement-trials layout strategies: re-place each declared scope trials - 1 more times with every
    other part frozen where the first placement put it, cost each placement by a quick trial plan, and keep
    the cheapest (trial 0 is the first placement). With the rest frozen, any cost difference comes from the
    scope. A trial that breaks a hard pin-proximity limit of a scoped part is refused. Returns the report."""
    c, design, recipe, seed = case.candidate, case.db.design, case.recipe, case.place_seed
    directory = case.directory / 'scoped-trials'
    count = len(design['components'])
    plan_options = dict(
        case.policy['global'],
        planner='mst-realize',
        grid_nm=plan_grid_nm(recipe.global_grid_um, case.bundle),
        seed=seed,
        diagnostics='summary',
    )

    def cost(candidate, cache):
        Path(cache).mkdir(parents=True, exist_ok=True)
        candidate.route(seconds=1, predicates=1, seed=seed)
        with candidate.fork() as fork:
            return plan_cost(fork.global_plan(**plan_options, cache_directory=cache))

    limits = proximity_limits(design)  # the board's hard pin-proximity limits (decouple included)

    def broken(candidate, scope):
        at = candidate.pads()
        return [
            ident
            for a, b, maximum, ident in limits
            if (design['pads'][a]['component'] in scope or design['pads'][b]['component'] in scope)
            and ((at[a].x - at[b].x) ** 2 + (at[a].y - at[b].y) ** 2) ** 0.5 > maximum
        ]

    report = []
    for k, strategy in enumerate(declared):
        scope = set(strategy['components']) or set(range(count))
        frozen = [i for i in range(count) if i not in scope]
        started = time.perf_counter()
        with c.fork() as base:
            best_cost, best_poses = cost(base, directory / f'scope-{k}' / 'trial-0'), None
        rows = [dict(trial=0, cost=best_cost)]
        # Only the scope moves: an annealing budget in proportion to the scope. Two starts stay: on a packed
        # board one start in two finds no legal pose. A plan without conflicts cannot be improved on.
        moves = max(150_000, 1_000_000 * len(scope) // count)
        for trial in range(1, strategy['params']['trials']):
            if best_cost == 0:
                rows.append(dict(trial=trial, status='skipped', failure='a trial plan without conflicts already found'))
                continue
            with c.fork() as candidate:
                placed = candidate.place_joint(
                    seconds=60,
                    seed=seed + 7919 * trial + 104_729 * k,
                    starts=2,
                    moves=moves,
                    boosts=case.boosts,
                    escape_scale_pct=recipe.escape_scale_pct,
                    halos=case.halos,
                    hard_halos=case.hard_halos,
                    inflation_pct=recipe.inflation_pct,
                    route_demand=recipe.route_demand,
                    bin_density=recipe.bin_density,
                    bin_target=recipe.bin_target,
                    frozen=frozen,
                )
                if placed.get('status') != 'native-legalized':
                    rows.append(dict(trial=trial, status=placed.get('status'), failure=placed.get('failure') or ''))
                    continue
                violations = broken(candidate, scope)
                if violations:
                    rows.append(dict(trial=trial, status='proximity', failure=','.join(violations[:4])))
                    continue
                poses = candidate.poses()
                kept = {
                    i: dict(x=poses[i].x, y=poses[i].y, angle_udeg=poses[i].angle_udeg, bottom=poses[i].bottom)
                    for i in scope
                }
                value = cost(candidate, directory / f'scope-{k}' / f'trial-{trial}')
                rows.append(dict(trial=trial, cost=value))
                if value < best_cost:
                    best_cost, best_poses = value, kept
        if best_poses:
            for i, pose in best_poses.items():
                c.set_pose(i, pose)
        chosen = min((r for r in rows if r.get('cost') is not None), key=lambda r: (r['cost'], r['trial']))['trial']
        report.append(
            dict(
                parts=len(scope),
                reason=strategy['reason'],
                chosen=chosen,
                rows=rows,
                seconds=round(time.perf_counter() - started, 1),
            )
        )
        costs = [r.get('cost') for r in rows]
        print(f'seed {seed} placement trials ({len(scope)} parts): costs {costs}, kept trial {chosen}', flush=True)
    return report


# ---- Part 7b: placement refined by the rail plan ----
#
# On one routing layer a three-pin part turned the wrong way makes two power nets cross; the joint placement
# objective cannot see that, the global plan can. refine_rails tries other rotations and small shifts of the
# parts on power nets and keeps what makes the plan cheaper, the plan being the one the finish will make.


def proximity_limits(design: Design) -> list[tuple[int, int, int, str]]:
    """The board's hard pin-proximity limits (Board.decouple included): [(pad a, pad b, maximum nm, id)]."""
    pad_of = {(design['components'][p['component']]['reference'], p['number']): i for i, p in enumerate(design['pads'])}
    limits = []
    for item in _intent(design).get('pin_proximity', []):
        a, b = (pad_of.get(tuple(end.rsplit('.', 1))) for end in (item['a'], item['b']))
        if a is not None and b is not None:
            limits.append((a, b, item['maximum_nm'], item['id']))
    return limits


def rail_plan_score(candidate: Candidate, case: Case, *, orders: int) -> tuple[int, int, int, int]:
    """Score of a placement for the rails: (unplanned connections, conflicting resources, strained connections,
    plan cost) of the finish's own plan (planner, grid, budget and engine options) made on a fork, with `orders`
    net orders instead of the run's RAIL_ORDERS."""
    with engine.options.scoped(rail_orders=str(orders)), candidate.fork() as fork:
        fork.route(seconds=1, predicates=1, seed=case.route_seed)  # the empty contact state review_placement audits
        plan = fork.global_plan(
            **dict(case.policy['global'], planner='mst-realize', grid_nm=case.plan_grid_nm, seed=case.route_seed,
                   diagnostics='summary')
        )  # fmt: skip
    return (
        plan.get('unplanned_connections') or 0,
        plan.get('conflicting_centerline_resources') or 0,
        len(plan.get('strained') or ()),
        plan.get('plan_cost') or 0,
    )


def worth_it(new: Sequence[int], old: Sequence[int], share: float = 0.02, strain_share: float = 0.05) -> bool:
    """A refinement move is kept when its score is lower and it removes an unplanned or conflicting
    connection, removes a strained one at a plan cost at most `strain_share` higher, or lowers the plan cost
    by more than `share` with those three unchanged. (Strain is a threshold on one path's length; trading a
    strained path for a costlier plan overall made the routed board worse on the example's seed 11.)"""
    if tuple(new) >= tuple(old):
        return False
    if tuple(new[:2]) < tuple(old[:2]):
        return True
    if tuple(new[:2]) > tuple(old[:2]):
        return False
    if new[2] < old[2]:
        return new[3] <= (1 + strain_share) * old[3]
    return new[2] == old[2] and new[3] < (1 - share) * old[3]


def _rotated(offset, delta_udeg):
    """A board offset turned with its owner by delta (KiCad rotation sense, as _in_board)."""
    t = math.radians(delta_udeg / 1e6)
    dx, dy = offset
    return round(dx * math.cos(t) + dy * math.sin(t)), round(-dx * math.sin(t) + dy * math.cos(t))


def _in_domain(component: Mapping[str, Any], pose: Mapping[str, Any]) -> bool:
    """A rotation the domain allows and, for a Region, an origin inside it (the bounds the placer clamps to)."""
    domain = component['domain']
    if pose['angle_udeg'] not in domain['rotations_udeg']:
        return False
    if domain['kind'] == 'Region':
        lo, hi = domain['points']
        return lo['x'] <= pose['x'] <= hi['x'] and lo['y'] <= pose['y'] <= hi['y']
    return True


def rail_moves(design: Design, poses: Array[engine.Pose], part: int, followers: Sequence[int]) -> list[tuple]:
    """The moves of one refinement candidate: every other rotation its domain allows at the same place, then
    shifts of 0.5 and 1.0 mm (whole steps of the domain's grid) in the four directions for a Region part.
    Its followers move rigidly with it. Returns [(label, {part: pose})], only moves that keep every moved
    part in its own domain."""
    component = design['components'][part]
    domain, home = component['domain'], poses[part].dictionary()
    group = [part, *followers]
    start = {j: poses[j].dictionary() for j in group}
    moves = []
    for angle in domain['rotations_udeg']:
        if angle == home['angle_udeg']:
            continue
        delta = angle - home['angle_udeg']
        moved = {}
        for j in group:
            dx, dy = _rotated((start[j]['x'] - home['x'], start[j]['y'] - home['y']), delta)
            moved[j] = dict(start[j], x=home['x'] + dx, y=home['y'] + dy,
                            angle_udeg=(start[j]['angle_udeg'] + delta) % 360_000_000)  # fmt: skip
        moves.append((f'rotate {angle // 1_000_000}', moved))
    if domain['kind'] == 'Region':
        grid = domain.get('grid_nm') or 0
        steps = sorted({max(grid, round(d / grid) * grid) if grid else d for d in (500_000, 1_000_000)})
        for step in steps:
            for name, (sx, sy) in (('+x', (1, 0)), ('-x', (-1, 0)), ('+y', (0, 1)), ('-y', (0, -1))):
                moved = {j: dict(start[j], x=start[j]['x'] + sx * step, y=start[j]['y'] + sy * step) for j in group}
                moves.append((f'shift {name} {step / 1e6:g} mm', moved))
    return [
        (label, moved)
        for label, moved in moves
        if not any(start[j]['bottom'] for j in group)  # the rotation sense of a bottom part is mirrored; not handled
        and all(_in_domain(design['components'][j], pose) for j, pose in moved.items())
    ]


def rail_candidates(case: Case) -> tuple[list[int], dict[int, list[int]], dict[int, list[int]], list[str]]:
    """The parts the refinement may move, their followers (cluster and cell members), the followers that
    must follow (cell members: their slot is authored), and notes on owners left alone. A candidate has a pad
    on a power net (preferred width above width), a domain that is not Fixed, and is not a cell member. An
    owner whose cell has laid copper, or whose member cannot leave its own domain, stays."""
    design, c = case.db.design, case.candidate
    refs = [comp['reference'] for comp in design['components']]
    rails = {n for n, net in enumerate(design['nets']) if net.get('preferred_width_nm', 0) > net.get('width_nm', 0)}
    cells = _intent(design).get('cells', [])
    members = {refs.index(ref) for cell in cells for ref in cell['slots']}
    followers: dict[int, set] = {}
    for cluster in c.placement_clusters()['clusters']:
        followers.setdefault(cluster['owner'], set()).update(cluster['members'])
    for cell in cells:
        followers.setdefault(refs.index(cell['owner']), set()).update(refs.index(ref) for ref in cell['slots'])
    copper_owners = {refs.index(cell['owner']) for cell in cells if cell.get('tracks') or cell.get('vias')}
    authored = {refs.index(cell['owner']): {refs.index(ref) for ref in cell['slots']} for cell in cells}
    chosen, notes = [], []
    for i, comp in enumerate(design['components']):
        pads = design['pads'][comp['first_pad'] : comp['first_pad'] + comp['pad_count']]
        if comp['domain']['kind'] == 'Fixed' or i in members or not any(p['net'] in rails for p in pads):
            continue
        if i in copper_owners:
            notes.append(f'{refs[i]}: owner of a cell with laid copper, not moved')
            continue
        if any(design['components'][j]['domain']['kind'] != 'Region' for j in followers.get(i, ())):
            notes.append(f'{refs[i]}: a member is not free to move with it (its domain is not a region), not moved')
            continue
        chosen.append(i)
    group = {i: sorted(followers.get(i, ())) for i in chosen}
    cell_only = {i: sorted(authored.get(i, ())) for i in chosen}
    return chosen, group, cell_only, notes


def refine_rails(case: Case, *, plans: int, seconds: float, orders: int, sweeps: int = 2) -> Report:
    """Greedy placement refinement judged by the rail plan (rail_plan_score), after placement is final and
    before anything is routed. Sweeps the candidates (rail_candidates) in index order, at most `sweeps` times;
    a cluster owner moves with its members and also alone, a cell owner only with its members. A move counts only
    when the engine's placement audit passes and no pin-proximity limit, cable entry or laid cell copper that held
    before breaks. Every move is judged by a plan of `orders` net orders, and the best one worth it (worth_it) is
    applied. The finish keeps its own, larger number of orders: comparing placements needs one yardstick, not the
    best plan, and each order is a whole negotiation.

    Stops at `plans` plans, which makes the result independent of the machine. `seconds` only guards against a
    stuck run; the report's `stopped` then says 'seconds', and the result depends on the machine's load.
    Returns the report: plans, seconds, score before and after, accepted moves (reference, old and new pose, score)."""
    from pcbdc.ffc import entries

    c, design, recipe = case.candidate, case.db.design, case.recipe
    started = time.perf_counter()
    refs = [comp['reference'] for comp in design['components']]
    chosen, followers, required, notes = rail_candidates(case)
    limits = proximity_limits(design)
    # The only copper before routing is the cells' declared copper. Its owners do not move (rail_candidates), so it is
    # read once: a candidate whose parts have moved refuses to hand out copper until it is routed again.
    copper = [r.dictionary() for r in c.copper()] if case.report.get('cell_copper') else []
    # Moving a part drops the laid copper of its nets, and a cell exit may sit on a part that moves.
    relay = bool(copper) or any(cell.get('exits') for cell in _intent(design).get('cells', []))

    def held(candidate):
        """The requirements a move must not break: met proximity limits, cable entries, legal laid copper."""
        at = candidate.pads()
        met = {i for a, b, m, i in limits if math.hypot(at[a].x - at[b].x, at[a].y - at[b].y) <= m}
        cables = {e['reference'] for e in entries(candidate) if e['edge_entry']} if recipe.ffc_entry else set()
        legal = [row[0] for row in candidate.copper_legality(copper)['results']] if copper else []
        return met, cables, legal

    def keeps(candidate, before):
        met, cables, legal = held(candidate)
        return met >= before[0] and cables >= before[1] and all(a or not b for a, b in zip(legal, before[2]))

    counts = dict(plans=0, illegal=0)

    def spent():
        """Which budget is used up: 'plans', 'seconds' or ''."""
        if counts['plans'] >= plans:
            return 'plans'
        return 'seconds' if time.perf_counter() - started >= seconds else ''

    def score_of(candidate, moved):
        """The score of a move on a fork, None when it is not legal."""
        with candidate.fork() as fork:
            try:
                for j, pose in moved.items():
                    fork.set_pose(j, pose)
            except engine.NativeError:
                counts['illegal'] += 1
                return None
            if fork.placement_report()['status'] != 'native-legalized' or not keeps(fork, baseline):
                counts['illegal'] += 1
                return None
            if relay:
                lay_cell_copper(fork, design, seed=case.route_seed, fresh=True)
            counts['plans'] += 1
            return rail_plan_score(fork, case, orders=orders)

    baseline = held(c)
    score = first = rail_plan_score(c, case, orders=orders)
    counts['plans'] += 1
    accepted, stopped = [], ''
    for sweep in range(sweeps):
        changed = False
        for part in chosen:
            poses = c.poses()
            best = None
            moves = rail_moves(design, poses, part, followers[part])
            if required[part] != followers[part]:
                # A cluster (the placer's own grouping, not authored) may also leave its members where they are.
                moves += [(label + ' alone', moved) for label, moved in rail_moves(design, poses, part, required[part])]
            for label, moved in moves:
                stopped = spent()
                if stopped:
                    break
                value = score_of(c, moved)
                if value is not None and worth_it(value, score) and (best is None or value < best[0]):
                    best = (value, label, moved)
            if best:
                value, label, moved = best
                before = {refs[j]: poses[j].dictionary() for j in moved}
                for j, pose in moved.items():
                    c.set_pose(j, pose)
                accepted.append(dict(reference=refs[part], move=label, sweep=sweep, before=before,
                                     after={refs[j]: pose for j, pose in moved.items()}, score=list(value)))  # fmt: skip
                score, changed = value, True
            if stopped:
                break
        if stopped or not changed:
            break
    if relay:  # also without an accepted move: the last judged fork has set the exits for its own poses
        laid = lay_cell_copper(c, design, seed=case.route_seed, fresh=True)
        if laid:
            case.report['cell_copper'] = laid
    return dict(
        candidates=[refs[i] for i in chosen],
        followers={refs[i]: [refs[j] for j in followers[i]] for i in chosen if followers[i]},
        notes=notes,
        orders=orders,
        plans=counts['plans'],
        illegal_moves=counts['illegal'],
        seconds=round(time.perf_counter() - started, 2),
        stopped=stopped or 'converged',
        score_before=list(first),
        score_after=list(score),
        score_terms=['unplanned', 'conflicts', 'strained', 'plan_cost'],
        accepted=accepted,
    )


def congestion_halos(
    library: Path | None,
    bundle: Path,
    retained: Mapping[str, Any],
    previous: Iterable[tuple[int, int]] = (),
    radius_mm: float = 2.5,
    step_nm: int = 250_000,
    cap_nm: int = 1_500_000,
) -> list[tuple[int, int]]:
    """Placement halos around checked opens: each open endpoint adds step_nm of halo to every component with a
    pad within radius_mm; halos compound across rounds up to cap_nm. A heuristic: the feedback loop keeps a
    round only when the checked opens fall. Returns [(component, nm)]."""
    drc = json.loads(Path(retained['check']['raw_report']).read_text())
    design = json.loads((Path(bundle) / 'design.json').read_text())
    owner = [p['component'] for p in design['pads']]
    with open_database(bundle, native_library=library) as db, db.candidate(retained['checkpoint']) as c:
        pads = [(p.x / 1e6, p.y / 1e6) for p in c.pads()]
    halos = dict(previous)
    for item in drc.get('unconnected_items', []):
        for end in item['items']:
            x, y = end['pos']['x'], end['pos']['y']
            near = {owner[i] for i, (px, py) in enumerate(pads) if (px - x) ** 2 + (py - y) ** 2 <= radius_mm**2}
            for part in near:
                halos[part] = min(cap_nm, halos.get(part, 0) + step_nm)
    return sorted(halos.items())


# ---- Part 8: links, critical nets and escapes on a candidate ----


def lay_declared_links(case: Case) -> Report:
    """Declared links (Board.link) and, with the recipe's local_connections, the achieved pin-locality pairs.

    Links are routed first, layer by layer, on their own layer only and without a via: at full width, then
    the ones still open at the run's hard-width floor (lowering.link_width_steps). Local-connection pairs are
    then repaired as links. Leaves the checked row 'authored-local-connections' as case.row and the per-link
    result in the case report."""
    c, design, report, recipe = case.candidate, case.db.design, case.report, case.recipe
    row = case.row
    pairs, skipped = local_connection_pairs(design, c.pads()) if recipe.local_connections else ([], [])
    operation = dict(requested_pairs=pairs, skipped=skipped)
    t = time.perf_counter()
    link_pairs_, link_width = [], {}
    if case.links:
        link_pairs_ = link_pairs(design, c.pads())
        layers = sorted({link['layer'] for link in case.links})
        steps = link_width_steps()

        def joined(check):
            group_of = {p: n for n, g in enumerate(check['connectivity'].get('groups', [])) for p in g['pads']}
            return lambda pair: group_of.get(pair[0]) is not None and group_of.get(pair[0]) == group_of.get(pair[1])

        for number, layer in enumerate(layers):
            todo = [(p, link) for p, link in zip(link_pairs_, case.links) if link['layer'] == layer]
            for attempt, pct in enumerate(steps):
                routed = route_links(
                    c, [p for p, _ in todo], layer, width_pct=pct, physical_digest=row['physical_digest'],
                    seed=case.route_seed,
                )  # fmt: skip
                operation.setdefault('links', []).append(
                    dict(
                        layer=layer,
                        width_pct=pct,
                        pairs=len(todo),
                        status=routed.get('status'),
                        termination=routed.get('termination'),
                    )
                )
                for _, link in todo:
                    link_width[link['id']] = pct
                if attempt + 1 == len(steps):
                    break
                # Which links are still open decides whether a narrower attempt is needed at all.
                label = pct or 'std'
                row = case.record(
                    c, case.directory / f'links-{layer}-{label}', 1, f'declared-links-{layer}-{label}pct',
                    previous=row, operation=dict(links=operation['links']), final=True,
                )  # fmt: skip
                report['iterations'].append(row)
                done = joined(row['check'])
                todo = [(p, link) for p, link in todo if not done(p)]
                if not todo:
                    break
            if number + 1 < len(layers):
                # The next layer's pass needs the copper state (and digest) this one left.
                row = case.record(
                    c, case.directory / f'links-{layer}', 1, 'declared-links-' + layer, previous=row,
                    operation=dict(links=operation['links']), final=True,
                )  # fmt: skip
                report['iterations'].append(row)
    if pairs:
        operation['route'] = c.repair_links(
            pairs,
            physical_digest=row['physical_digest'],
            seconds=60,
            expansions=2_000_000,
            predicates=20_000_000,
            grid_nm=100_000,
            seed=case.route_seed,
        )
    report['local_connections_s'] = time.perf_counter() - t
    local = case.record(
        c, case.directory / 'local-connections', 1, 'authored-local-connections', previous=row,
        operation=operation, final=True,
    )  # fmt: skip
    report['iterations'].append(local)
    if not local['accepted']:
        raise ValueError('Authored local connections failed independent acceptance')
    row = local
    if case.links:
        group_of = {p: n for n, g in enumerate(row['check']['connectivity'].get('groups', [])) for p in g['pads']}
        report['links'] = [
            dict(
                id=link['id'],
                connected=group_of.get(a) is not None and group_of.get(a) == group_of.get(b),
                width_pct=link_width.get(link['id']),
            )
            for link, (a, b) in zip(case.links, link_pairs_)
        ]
        narrow = [
            f'{x["id"]} at {x["width_pct"]} %'
            for x in report['links']
            if x['connected'] and x['width_pct'] and x['width_pct'] < 100
        ]
        if narrow:
            print(f'seed {case.seed} declared links below full width: ' + ', '.join(narrow), flush=True)
    return row


def lay_critical_nets(case: Case) -> list[Report]:
    """Critical nets first, on the bare board (cells and declared links only): each pair as one fat trace on
    net A, split into the two tracks, net B joined to its track and length-matched; then each critical single
    net in its own call, so a net that cannot be finished here does not end the pass for the others. Every
    later pass sees this copper as given. Returns the stage report (one row per pair or net)."""
    c = case.candidate
    report = []
    for a, b, w, g in case.split_pairs:
        # Trials on forks: both side assignments with the ordinary 1 mm thin tail at through-hole pads, then
        # with 3.5 mm if neither is complete within the limits (an inner pin of a 2.54 mm field needs it).
        # The best one is then laid on the board itself.
        trials = []
        for tail_nm in (1_000_000, 3_500_000):
            for side in (0, 1):
                with c.fork() as trial:
                    trials.append(lay_pair(case, trial, a, b, w, g, side, tail_nm))
            if pair_rank(case, min(trials, key=lambda r: pair_rank(case, r)))[:2] == (False, 0.0):
                break
        best = min(trials, key=lambda r: pair_rank(case, r))
        laid = lay_pair(case, c, a, b, w, g, best['side'], round(best['tail_mm'] * 1e6))
        laid['trials'] = [
            dict(
                side=x['side'],
                tail_mm=x['tail_mm'],
                complete=x['complete'],
                uncoupled_mm=x['uncoupled_mm'],
                skew_mm=x['skew_mm'],
                matched=x['matched'],
            )
            for x in trials
        ]
        report.append(laid)
    for net in case.critical_singles:
        report.append(dict(nets=[net], route=route_only(case, c, [net])))
    engine.options.set(pair_split_off='1')  # later polish passes keep the pair tracks as laid
    return report


def route_only(
    case: Case, target: Candidate, names: Sequence[str], fat: str | None = None, bridge: bool = False
) -> Report:
    """Route only the named nets on `target` (net `fat` planned at its preferred width, `bridge`: join the
    nets to an existing split track). The grid, seed and via cost are those of the earlier passes, so the
    router continues from the copper already laid; no global guides, hence a larger label budget."""
    saved = {k: engine.options.get(k) for k in ('plan_power_widths', 'hard_width_nets', 'hard_width_floor_pct')}
    engine.options.set(route_only=','.join(names))
    if fat:
        engine.options.set(plan_power_widths='2', hard_width_nets=fat, hard_width_floor_pct='100')
    if bridge:
        engine.options.set(pair_bridge=','.join(names))
    engine.options.set(maze_labels='2000000')
    try:
        routed = target.route(
            seconds=30, expansions=4_000_000, predicates=80_000_000, grid_nm=100_000, seed=case.route_seed
        )
        return dict(status=routed.get('status'), termination=routed.get('termination'))
    finally:
        engine.options.set(route_only='')
        engine.options.set(pair_bridge=None)
        engine.options.set(maze_labels=None)
        engine.options.set(**saved)


def lay_pair(case: Case, target: Candidate, a: str, b: str, w: int, g: int, side: int, tail_nm: int) -> Report:
    """One pair on `target`: net a fat (thin only within tail_nm of a through-hole pad), split with net b's
    track on `side` (0: nearer b's pads, 1: the other), b joined through its track, a final cleanup, then a
    trombone on the shorter net until the skew is within 60 % of the pair's limit. Returns the pair report."""
    from pcbdc.audits import pair_metrics

    net_index = {n['name']: i for i, n in enumerate(case.db.design['nets'])}
    with engine.options.scoped(pair_tail_nm=str(tail_nm)):
        first = route_only(case, target, [a], fat=a)
    engine.options.set(pairs=f'{a}|{b}|{w}|{g}', pair_only='1', pair_side=str(side))
    try:
        split = target.polish_copper()
    finally:
        engine.options.set(pairs=case.all_pairs)
        engine.options.set(pair_only=None)
        engine.options.set(pair_side=None)
    second = route_only(case, target, [b], bridge=bool(split.get('pairs_split')))
    # Final cleanup first, so the lengths measured and matched below are the ones the board keeps: a redundant
    # second connection to a pad, removed by the final cleanup, would otherwise be counted and matched.
    cleaned = target.cleanup_copper(seconds=5.0, final=True).get('status') if case.recipe.pair_cleanup else None

    def measure():
        tracks = {net_index[a]: [], net_index[b]: []}
        for m in target.copper():
            if m.net in tracks and not m.drill_nm:
                tracks[m.net].append((m.x1, m.y1, m.x2, m.y2, m.width_nm, m.layers))
        groups = {}
        for group in target.connectivity().get('groups', []):
            if group['net'] in tracks:
                groups[group['net']] = groups.get(group['net'], 0) + 1
        complete = all(groups.get(n, 0) == 1 for n in tracks)
        metrics = pair_metrics(tracks[net_index[a]], tracks[net_index[b]], g) if all(tracks.values()) else None
        return complete, metrics

    complete, m = measure()
    matched = None
    skew_limit_nm = case.pair_limits[a][1] * 1e6
    if complete and m is not None and m['skew_nm'] > 0.6 * skew_limit_nm and case.recipe.pair_match:
        engine.options.set(
            pairs=f'{a}|{b}|{w}|{g}', pair_only='1', pair_split_off='1', pair_match_nm=str(round(0.6 * skew_limit_nm))
        )
        try:
            polished = target.polish_copper()
        finally:
            engine.options.set(pairs=case.all_pairs)
            engine.options.set(pair_only=None)
            engine.options.set(pair_split_off=None)
            engine.options.set(pair_match_nm=None)
        matched = dict(
            status=polished.get('status'),
            tracks=polished.get('pairs_matched'),
            refused=polished.get('pair_match_refused'),
            added_mm=polished.get('pair_match_mm'),
            skew_before_mm=m['skew_nm'] / 1e6,
        )
        complete, m = measure()
    return dict(
        pair=[a, b],
        side=side,
        tail_mm=tail_nm / 1e6,
        cleanup=cleaned,
        a=first,
        split=split.get('pairs_split'),
        refused=split.get('pairs_refused'),
        split_mm=split.get('pair_mm'),
        b=second,
        complete=complete,
        matched=matched,
        skew_mm=None if m is None else m['skew_nm'] / 1e6,
        uncoupled_mm=None if m is None else max(m['uncoupled_a_nm'], m['uncoupled_b_nm']) / 1e6,
    )


def pair_rank(case: Case, result: Mapping[str, Any]) -> tuple[bool, float, float, float]:
    """Order of pair trials: complete first, then the least excess over the pair's limits, then uncoupled
    length and skew."""
    limit_uncoupled, limit_skew = case.pair_limits[result['pair'][0]]
    if result['uncoupled_mm'] is None:
        return (not result['complete'], 1e9, 1e9, 1e9)
    excess = max(0.0, result['uncoupled_mm'] - limit_uncoupled) + max(0.0, result['skew_mm'] - limit_skew)
    return (not result['complete'], excess, result['uncoupled_mm'], result['skew_mm'])


def fanout_pads(design: Design, fanout_first: str) -> tuple[list[int], list[int]]:
    """(small, large): the fine-pitch pads that get their escapes before the plan. small: parts up to 16 pads
    when the recipe enables the stage, plus every part a fanout-first layout strategy names; large: the other
    fine-pitch parts (not with fanout_first 'small')."""
    declared = {i for s in layout_strategies(design, 'fanout-first') for i in s['components']}
    whole = fanout_first in ('small', 'auto', 'fine-pitch')
    small = fine_pitch_pads(design, max_pads=16) if whole else []
    small += [p for p in fine_pitch_pads(design) if design['pads'][p]['component'] in declared and p not in set(small)]
    large = [p for p in fine_pitch_pads(design) if p not in set(small)] if whole and fanout_first != 'small' else []
    return small, large


def fanout_trial(case: Case, small: list[int], large: list[int]) -> tuple[Report, list[int]]:
    """Decide which large fine-pitch packages get their escapes before the plan; returns (trial report, kept
    large pads). Their via rings can wall off the plan on some placements, so a trial plan with all of them
    is compared with the plan of the bare board (kept when it costs at most 2 x base + 10), retried with up
    to trial_reseeds other route seeds (an accepted reseed becomes the case's route seed), judged again
    against the small packages' plan alone, and when still rejected the package sides at fault are found by
    group testing within fanout_trial_seconds; what is untested then gets no early escapes."""
    c, row, recipe, design, directory = case.candidate, case.row, case.recipe, case.db.design, case.directory
    t = time.perf_counter()
    plan_options = dict(
        case.policy['global'], planner='mst-realize', grid_nm=case.plan_grid_nm, seed=case.route_seed,
        diagnostics='summary',
    )  # fmt: skip

    def summary(report):
        return dict(
            conflicts=report.get('conflicting_centerline_resources'), unplanned=report.get('unplanned_connections')
        )

    def plan_with(pads, cache, options):
        with c.fork() as fork:
            fork.protect_checked_connectivity(
                row['check']['connectivity'],
                physical_digest=row['physical_digest'],
                board_sha256=row['physical_digest'],
            )
            fork.package_access_realize(
                seconds=30, pads=pads, diagnostics='summary', plane_taps_first=recipe.plane_taps_first
            )
            return fork.global_plan(**options, cache_directory=directory / 'fanout-trial' / cache)

    (directory / 'fanout-trial').mkdir(parents=True, exist_ok=True)
    with c.fork() as base_fork:
        base_plan = base_fork.global_plan(**plan_options, cache_directory=directory / 'fanout-trial' / 'base')
    base_cost = plan_cost(base_plan)
    sides, kept = [], []
    # One trial with every large side first; the sides are tried one by one only when it is clearly worse.
    all_plan = plan_with(small + large, 'all', plan_options)
    all_keep = plan_cost(all_plan) <= 2 * base_cost + 10
    reseeded = 0
    for attempt in range(1, recipe.trial_reseeds + 1):
        # A rejected joint trial is usually a plan that did not settle; another route seed often does.
        if all_keep:
            break
        alt = dict(plan_options, seed=(plan_options['seed'] or 0) + 7919 * attempt)
        alt_plan = plan_with(small + large, f'all-{attempt}', alt)
        if plan_cost(alt_plan) <= 2 * base_cost + 10:
            all_plan, all_keep, plan_options, reseeded = alt_plan, True, alt, attempt
            case.route_seed = alt['seed']
    limit = 2 * base_cost + 10
    reference = None
    if not all_keep and small:
        # The joint trial also carries the small packages' escapes, which are laid in any case. When their plan
        # alone already costs as much, the large packages are not what makes the difference: judge the joint
        # trial, and the groups after it, against the small-only plan.
        reference = plan_with(small, 'small', plan_options)
        limit = max(limit, 2 * plan_cost(reference) + 10)
        all_keep = plan_cost(all_plan) <= limit
    groups = sorted(pad_sides(design, large).items())
    if all_keep or recipe.fast_fanout_trial:
        kept = list(large)
        sides = [
            dict(
                component=design['components'][component]['reference'],
                side=side,
                pads=len(group),
                plan=summary(all_plan),
                kept=True,
                joint=True,
            )
            for (component, side), group in groups
        ]
        groups = []
    # Rejected joint trial: group testing. The packages are split in two groups and each is tried as a whole; a
    # group that passes is kept with one plan, one that fails is halved again (whole packages first, then the
    # sides of one package) and its halves wait behind the groups not yet tried. Breadth first, so the budget
    # goes to keeping what is fine before narrowing down what is not.
    fallback_started = time.perf_counter()
    plans = untested = 0

    def name_of(component):
        return design['components'][component]['reference']

    def halves(items):
        components = sorted({component for (component, _), _ in items})
        if len(components) > 1:
            first = set(components[: len(components) // 2])
            return [item for item in items if item[0][0] in first], [item for item in items if item[0][0] not in first]
        return items[: len(items) // 2], items[len(items) // 2 :]

    waiting = [half for half in halves(groups) if half] if len(groups) > 1 else ([groups] if groups else [])
    while waiting:
        items = waiting.pop(0)
        if time.perf_counter() - fallback_started > recipe.fanout_trial_seconds:
            untested += len(items)
            sides.extend(
                dict(component=name_of(component), side=side, pads=len(group), kept=False, untested=True)
                for (component, side), group in items
            )
            continue
        pads = [p for _, group in items for p in group]
        label = '+'.join(sorted({name_of(component) for (component, _), _ in items}))[:60]
        label += f'-{items[0][0][1]}' if len(items) == 1 else ''
        group_plan = plan_with(small + kept + pads, f'{plans:02d}-{label}', plan_options)
        plans += 1
        passed = plan_cost(group_plan) <= limit
        if passed or len(items) == 1:
            if passed:
                kept.extend(pads)
            sides.extend(
                dict(
                    component=name_of(component),
                    side=side,
                    pads=len(group),
                    plan=summary(group_plan),
                    kept=passed,
                    group=len(items),
                )
                for (component, side), group in items
            )
        else:
            waiting.extend(half for half in halves(items) if half)
    trial = dict(
        reseeded=reseeded,
        route_seed=plan_options['seed'],
        base=summary(base_plan),
        small=summary(reference) if reference else None,
        limit=limit,
        all=dict(summary(all_plan), kept=all_keep),
        sides=sides,
        large_pads=len(large),
        kept_pads=len(kept),
        seconds=time.perf_counter() - t,
        fallback=dict(
            plans=plans,
            untested_sides=untested,
            budget_s=recipe.fanout_trial_seconds,
            seconds=round(time.perf_counter() - fallback_started, 1),
        ),
    )
    return trial, kept


def access_context_artifacts(
    candidate: Candidate, data: Mapping[str, Any], directory: Path, *, all_iterations: bool = True
) -> Report:
    """Views of the guided router's access-context plan: its allocation (summary or full), the placement
    checkpoint, the allocation maps and, with all_iterations, one KiCad export per planner sweep."""
    from pcbdc.views import iteration_guides, render_coordinated

    directory.mkdir(parents=True, exist_ok=True)
    if all_iterations:
        save(directory / 'allocation.json', data)
    else:
        save(directory / 'allocation-summary.json', planner_summary(data))
    candidate.save(directory / 'placement.pcst')
    result = render_coordinated(candidate, data, directory / 'maps', final_only=not all_iterations)
    checkpoints = []
    for sweep in data['coordination']['iterations'] if all_iterations else []:
        i = sweep['iteration']
        proposal = iteration_guides(data, i)
        save(directory / f'iteration-{i:04d}.json', proposal)
        exported = export_kicad(candidate, directory / f'iteration-{i:04d}.kicad_pcb', global_guides=proposal)
        checkpoints.append(
            dict(
                iteration=i,
                export_s=exported['export_s'],
                scope='exact placement plus drawn proposal; no copper/connectivity claim',
            )
        )
    result['checkpoints'] = checkpoints
    return result


# ---- Part 9: bundle passes ----


def free_module_pass(
    recipe: Recipe, library: Path | None, policy: Report, output: Path, board: str, seed: int
) -> tuple[Path, Report | None, Report | None]:
    """Parts a board declares as free modules (layout_strategy 'free-module', their attached cutouts as
    travelling keep-outs) are placed first, among placement_trials sub-seeds; the board is then built again
    with them fixed there, so the cutouts become real. Returns (bundle, the modules' poses or None, report)."""
    base = output / 'bundles' / board
    declared = [s['parts'][0] for s in layout_strategies(base, 'free-module')]
    if not declared:
        # run_boards compiled bundles/<board> once, before the workers start.
        return base, None, None
    best, rows = place_with_trials(recipe, library, policy, base, seed, output / 'module-trials' / f'{board}-s{seed}',
                                   recipe.placement_trials, refs=declared)  # fmt: skip
    fixed = output / 'bundles' / f'{board}-modules-s{seed}'
    write_bundle(board, fixed, recipe.build_args or None, poses=best['poses'], seed=seed)
    report = dict(board=board, seed=seed, poses=best['poses'], chosen_trial=best['trial'], trials=rows,
                  source='layout_strategy')  # fmt: skip
    save(fixed / 'module-poses.json', report)
    return fixed, best['poses'], report


def pin_swap_pass(
    recipe: Recipe,
    library: Path | None,
    output: Path,
    board: str,
    seed: int,
    base: Path,
    poses: Mapping[str, Pose] | None,
) -> Path:
    """Place once on the authored netlist, assign the board's pin-swap groups to that placement and publish
    the swapped bundle <board>-swaps-s<seed> (firmware bit map in pin-swaps.json). A coupling weight other than
    1 scales the soft relationship weights of the bundle the case routes."""
    engine.options.set(**placement_options(base))
    design = json.loads((base / 'design.json').read_text())
    coupling = recipe.coupling_weight
    swapping = recipe.pin_swaps and bool(pin_plan.declared_groups(design))
    if not swapping and coupling == 1:
        return base

    def couple(data):
        for relation in data.get('relationships', []):
            relation['weight'] *= coupling
        prepare_pair_routing(data, recipe.pairs or recipe.critical_first)
        data['semantic_hash'] = ''
        data['semantic_hash'] = hashlib.sha256(canonical(data).encode()).hexdigest()
        return data

    build_args = recipe.build_args or None
    bundle = base
    if coupling != 1:
        bundle = output / 'bundles' / f'{board}-coupling-s{seed}'
        write_bundle(board, bundle, build_args, transform=couple, poses=poses)
    moves, groups = {}, []
    if swapping:
        with open_database(bundle, native_library=library) as db, db.candidate() as c:
            place_joint(c, recipe, seed=seed, halos=declared_halos(bundle), hard_halos=hard_clearances(recipe, bundle))
            pads = [(p.x / 1e6, p.y / 1e6) for p in c.pads()]
        moves, groups = pin_plan.plan(design, pads)
    target = output / 'bundles' / f'{board}-swaps-s{seed}'
    write_bundle(board, target, build_args, seed=seed, poses=poses,
                 transform=lambda data: pin_plan.apply(couple(data), moves))  # fmt: skip
    save(target / 'pin-swaps.json', dict(board=board, seed=seed, groups=groups,
                                         scope='placement-aware assignment on the authored-netlist placement',
                                         moves=sorted([d, s] for d, s in moves.items())))  # fmt: skip
    return target
