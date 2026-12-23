# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Layout parasitics: the electrical elements of the routed copper of a saved board, as a small network between the
pads of each net, for the layout evaluation of a board's analyses (spice.py, `pcbdc sim BOARD --layout PATH`).

The copper comes from the exact saved KiCad board: kicad_worker.py reads it under KiCad's own Python (mode
'extract') and returns plain data, cached by the board file's hash. Everything after that is plain Python and runs
without KiCad, so the network can be built and tested from canned geometry.

    layout = Layout.load('runs/x/board/seed-1/final/final.kicad_pcb', stack)   # the saved board, read once
    copper = layout.net('3V3')                                                 # NetCopper: pads, branches
    copper.pads['U1.8']                       # the node of a pad; its branches lead to the other pads' nodes
    [b.what for b in copper.branches]         # 'track In1.Cu 12.4 mm, 0.25 mm wide', 'via F.Cu-B.Cu', ...

What each branch holds, and where it comes from:
  R  tracks: rho L / (w t); vias: the power audit's barrel and ring bound, shared over the via's spans. The same
     formulas as power_audit.py, at the mode's temperature (copper 0.393 %/K).
  L, C  over a reference plane: from the line's characteristic impedance and permittivity (pcbdc.transmission),
     L' = Z0 / v and C' = 1 / (v Z0) per length, the capacitance to that plane. Without a plane: the partial
     self-inductance of a straight bar (Rosa 1908, in F. W. Grover, "Inductance Calculations", 1946), an estimate
     that ignores where the current returns; no capacitance. Vias: the barrel inductance of D. Goldfarb and
     R. A. Pucel, "Modeling via hole grounds in microstrip", IEEE Microwave Guided Wave Lett. 1, 1991: an estimate
     that, like the bar's, does not know where the return current flows.
  Contacts: copper joins where KiCad reports two objects touching. Where they touch away from a centre line (a track
  ending at a pad's edge or on another track's side, overlapping end caps, a track passing over a pad) a straight
  piece joins the two points (_reach), as wide as the narrower copper, so no copper is skipped: the length between
  two pads is never shorter than their copper's centre lines from pad centre to pad centre.
  Series runs of tracks and vias between junctions are merged into one branch (R and L added, C split to the two
  ends), which keeps the network small. A branch whose delay reaches a sixth of the fastest edge the analysis
  has is written as an ngspice transmission line (T) with its series resistance; a shorter one as lumped R, L and
  half its capacitance at each end (the usual criterion: H. Johnson and M. Graham, "High-Speed Digital Design",
  1993, section 4.4).

`LIMITS` lists model limitations and is included in every layout row.

A path between two pads of a net (route) is the network's shortest way between them, with its length, resistance
and inductance; support_paths judges a datasheet need's copper by it (path_mm, loop_nh in circuit/support.py):

    path = layout.route('3V3', 'U1.1', 'C2.1')  # CopperPath, or None when no copper joins them
    path.length_m, path.ohms, path.henries, path.complete, path.words()

Parts
  1. Reading a saved board: Layout.load, the cache, the KiCad worker request
  2. The network of one net: NetCopper, build_net and its steps
  3. Merging series runs: reduce
  4. Estimates: partial inductance of a bar, via barrel inductance, layer heights
  5. The layout in a deck: LayoutPlan, layout_item, load, ScaledLayoutPlan (branches scaled, for sensitivities)
  6. The unknowns of a layout before there is one: ParasiticPlan (pad parasitics, currents into pins)
  7. Evaluating a board's analyses on a layout: read_layout, evaluate_layout (the run's layout_sim stage)
  8. Routed paths between pads: CopperPath, route, measure
  9. Datasheet needs judged by their copper: support_paths (the run's measure_support_paths stage)
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from pcbdc.power_audit import track_resistance, via_resistance
from pcbdc.project import cache_root
from pcbdc.sim.spice import Plan, _num
from pcbdc.transmission import line_on, missing, stack_of

if TYPE_CHECKING:
    from pcbdc.board import Report

MU0 = 4e-7 * math.pi
RHO_20C = 1.7241e-8  # ohm m, annealed copper at 20 C (as power_audit.ConductorGraph)
ALPHA = 0.00393  # 1/K
EDGE_SHARE = 6  # a branch whose delay is at least edge / EDGE_SHARE is a transmission line
COPPER_MIN = 1e-6  # ohms written for a branch of no resistance (R_MIN, 1 mohm, would add up over short pieces)
FORMAT = 1  # of the extracted geometry and the network; raised when either changes meaning
LIMITS = (
    'no coupling between nets (crosstalk, mutual inductance of neighbouring tracks)',
    'return paths: a plane is one node, so its spreading resistance and inductance, splits and slots in it and '
    'the detour of a return current around them are not seen',
    'no skin or proximity effect: resistances are DC values',
    'pads and contacts: a pad is one node at its centre, reached from where a track meets it by a straight piece '
    'as wide as its narrow side, and touching copper away from centre lines by such a piece (the power audit '
    'charges them as a bound)',
    'inductance without a reference plane, and via inductance, are closed-form estimates',
    'no dielectric loss and no dispersion; line parameters are static (quasi-TEM)',
)

# ---- Part 1: reading a saved board ----


@dataclass
class Layout:
    """The copper of a saved board: its file and hash, the geometry the worker read, the stackup materials, and the
    network of each net on request (net)."""

    path: Path
    sha256: str
    geometry: Report
    stack: Report
    plating_m: float = 12e-6
    temperature_c: float = 25.0
    _nets: dict = field(default_factory=dict)

    @classmethod
    def load(cls, board: Path | str, stack: Report, **settings: Any) -> Layout:
        """Read a saved .kicad_pcb (or the final board of a run seed directory) through KiCad's Python, once per
        content: the result is cached under <cache>/sim/layout/<hash>.json."""
        path = find_board(board)
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        cached = cache_root() / 'sim' / 'layout' / f'{geometry_key(sha)}.json'
        try:
            geometry = json.loads(cached.read_text())
        except (OSError, ValueError):
            geometry = _read_with_kicad(path)
            if geometry.get('board_sha256') != sha:
                raise RuntimeError(f'{path} changed while it was read')
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.with_suffix('.tmp').write_text(json.dumps(geometry))
            cached.with_suffix('.tmp').replace(cached)
        return cls(path, sha, geometry, stack, **settings)

    def net(self, name: str) -> NetCopper | None:
        """The network of one net, or None when the board has no copper of it."""
        if name not in self._nets:
            data = self.geometry['nets'].get(name)
            self._nets[name] = None if data is None else build_net(name, data, self)
        return self._nets[name]

    def route(self, net: str, a: str, b: str) -> CopperPath | None:
        """The routed path between two pads of a net (route), or None."""
        copper = self.net(net)
        return None if copper is None else route(copper, a, b, self.geometry['layers'])

    @property
    def rho(self) -> float:
        return RHO_20C * (1 + ALPHA * (self.temperature_c - 20))


def geometry_key(sha256: str) -> str:
    """The cache key of a board's extracted geometry: the board file's hash and FORMAT."""
    return hashlib.sha256(json.dumps(dict(board=sha256, format=FORMAT)).encode()).hexdigest()


def find_board(path: Path | str) -> Path:
    """A .kicad_pcb as given, or in a run seed directory the board of its final KiCad review."""
    path = Path(path)
    if path.is_file():
        return path
    found = sorted((path / 'final').glob('*.kicad_pcb')) if path.is_dir() else []
    if not found:
        raise FileNotFoundError(f'{path}: no saved board (a .kicad_pcb, or a run seed directory with final/)')
    return found[-1]


def _read_with_kicad(board):
    """Ask the KiCad worker for the copper of every net of the saved board (kicad_worker.extract_copper)."""
    from pcbdc.check import KICAD_TIMEOUT_SCALE, KICAD_WORKER

    request = json.loads(board.with_suffix('.request.json').read_text())
    with tempfile.TemporaryDirectory() as tmp:
        path, result = Path(tmp) / 'extract.json', Path(tmp) / 'copper.json'
        path.write_text(json.dumps(dict(mode='extract', bundle=request['bundle'], output=str(board),
                                        result=str(result), json_sha256=request.get('json_sha256'))))  # fmt: skip
        KICAD_WORKER.call(path, 120 * KICAD_TIMEOUT_SCALE)
        return json.loads(result.read_text())


# ---- Part 2: the network of one net ----


@dataclass
class Branch:
    """A two-terminal piece of copper between nodes a and b: series ohms and henries, farads to reference planes
    ({(net, layer): F}), delay in s (lines over a plane), the objects it came from, whether its L is an estimate
    rather than a line parameter, and its length."""

    a: str
    b: str
    ohms: float
    henries: float
    farads: dict
    delay_s: float
    sources: list
    what: list
    estimate: bool = False
    length_m: float = 0.0  # along the copper: a track's centre line, a via's barrel between its two layers

    @property
    def z0(self) -> float | None:
        """sqrt(L / C) of a branch over one plane; None otherwise."""
        c = sum(self.farads.values())
        return math.sqrt(self.henries / c) if c and len(self.farads) == 1 and not self.estimate else None


@dataclass
class NetCopper:
    """The network of one net: pads {REF.PAD: node}, zones {layer: node} (a filled zone is one node), branches,
    the groups of pads no copper joins (opens) and notes."""

    net: str
    pads: dict
    zones: dict
    branches: list
    opens: list
    notes: list


def build_net(name: str, data: Mapping[str, Any], layout: Layout) -> NetCopper:
    """The network of one net from the worker's geometry: nodes at pads, via layers, zones and track ends; joins
    where KiCad reports contact; a branch per track piece and via span; series runs merged."""
    nodes = _Nodes()
    objects = {o['id']: o for kind in ('pads', 'tracks', 'vias', 'zones') for o in data[kind]}
    splits, bridges = _join_contacts(data, objects, nodes)
    branches = _track_branches(data, splits, nodes, layout) + _via_branches(data, nodes, layout)
    branches += [_bridge(bridge, layout) for bridge in bridges]
    pads = {f'{p["ref"]}.{p["pad"]}': nodes.find(f'pad:{p["ref"]}.{p["pad"]}') for p in data['pads']}
    branches = [_rename(b, nodes) for b in branches]
    used = {n for b in branches for n in (b.a, b.b)} | set(pads.values())
    zones = {z['layer']: nodes.find(f'zone:{z["id"]}') for z in data['zones']}  # a zone nothing joins is no node
    zones = {layer: node for layer, node in zones.items() if node in used}
    for b in branches:  # a track's capacitance to a plane of its own net is no element of the circuit
        b.farads = {k: v for k, v in b.farads.items() if k[0] != name}
    keep = set(pads.values()) | set(zones.values())
    branches = reduce(branches, keep)
    return NetCopper(name, pads, zones, branches, _opens(pads, zones, branches), [])


class _Nodes:
    """Node names with union-find: objects in direct contact share a node."""

    def __init__(self):
        self.parent = {}

    def find(self, key):
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def join(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _point(layer, xy):
    return f'pt:{layer}:{round(xy[0] / 10)}:{round(xy[1] / 10)}'


def _join_contacts(data, objects, nodes):
    """Join the nodes of objects in contact; returns {track id: [points where something joins it between its ends]}
    and the bridges: short pieces of copper where two objects touch away from their centre lines (Bridge). A join
    never skips copper: the length between two pads is never shorter than their copper's centre lines."""
    splits, bridges = defaultdict(list), []
    for t in data['tracks']:
        nodes.find(_point(t['layer'], t['a']))
        nodes.find(_point(t['layer'], t['b']))
    for first, second in data['contacts']:
        a, b = objects.get(first), objects.get(second)
        if a is None or b is None:
            continue
        kinds = (_kind(a), _kind(b))
        if kinds == ('track', 'track'):
            _track_contact(a, b, nodes, splits, bridges)
        elif 'track' in kinds:
            track, other = (a, b) if kinds[0] == 'track' else (b, a)
            _object_contact(track, other, nodes, splits, bridges)
        else:
            common = sorted(set(_layers(a)) & set(_layers(b)))
            if common:
                nodes.join(_node_on(a, common[0]), _node_on(b, common[0]))
    return splits, bridges


def _kind(o):
    return 'track' if 'width' in o else 'via' if 'diameter' in o else 'pad' if 'ref' in o else 'zone'


def _at(o):
    return o['at'] if 'at' in o else ((o['a'][0] + o['b'][0]) / 2, (o['a'][1] + o['b'][1]) / 2)


def _layers(o):
    return [o['layer']] if 'layer' in o else o['layers']


def _node_on(o, layer):
    """The node of a pad, via (on one layer) or zone."""
    kind = _kind(o)
    if kind == 'pad':
        return f'pad:{o["ref"]}.{o["pad"]}'
    if kind == 'via':
        return f'via:{o["id"]}:{layer}'
    return f'zone:{o["id"]}'


def _track_contact(a, b, nodes, splits, bridges):
    """Two touching tracks: shared ends are one node already; an end on the other's middle splits it there; centre
    lines that cross split both where they cross; otherwise their end caps overlap, and the two nearest ends are
    bridged by a piece of copper of that length (bridges), not joined into one node."""
    ends = lambda t: (tuple(t['a']), tuple(t['b']))
    if any(math.dist(p, q) <= 20 for p in ends(a) for q in ends(b)):
        for p in ends(a):
            for q in ends(b):
                if math.dist(p, q) <= 20:
                    nodes.join(_point(a['layer'], p), _point(b['layer'], q))
        return
    width = min(a['width'], b['width'])
    for track, other in ((a, b), (b, a)):
        for p in ends(track):
            if _distance(p, other) <= other['width'] / 2 + 20:
                at = _projection(p, other)
                splits[other['id']].append(at)
                _reach(nodes, bridges, other, _point(track['layer'], p), p, at, width, 'join of a track end')
                return
    cross = _crossing(a, b)
    if cross is not None:
        splits[a['id']].append(cross)
        splits[b['id']].append(cross)
        return
    p, q = min(((p, q) for p in ends(a) for q in ends(b)), key=lambda pq: math.dist(*pq))
    _reach(nodes, bridges, b, _point(a['layer'], p), p, q, width, 'join between overlapping track ends')


def _object_contact(track, other, nodes, splits, bridges):
    """A track touching a pad or via: joined where the object's centre projects onto it (split there when that is
    not an end), with a piece from there to the centre as wide as the pad's narrow side or the via."""
    centre = _at(other)
    at = _projection(centre, track)
    if min(math.dist(at, track['a']), math.dist(at, track['b'])) > 20:
        splits[track['id']].append(at)  # the track passes over the pad or via
    else:
        at = min((track['a'], track['b']), key=lambda e: math.dist(e, at))
    width = min(other['size']) if _kind(other) == 'pad' else other['diameter']
    what = f'from the {_kind(other)} centre to a track'
    _reach(nodes, bridges, track, _node_on(other, track['layer']), centre, at, width, what)


class Bridge(NamedTuple):
    """A short piece of copper between node a (at point p) and the point q of `track`'s layer: where a track ends
    on another's side, overlapping end caps, a track joining a pad or via away from its centre."""

    track: dict
    a: str
    p: tuple
    q: tuple
    width: float
    what: str


def _reach(nodes, bridges, track, node, p, q, width, what):
    """Join node (at p) to the point q on track's layer: one node when they are within 20 nm, else a Bridge."""
    if math.dist(p, q) <= 20:
        nodes.join(node, _point(track['layer'], q))
    else:
        bridges.append(Bridge(track, node, tuple(p), tuple(q), width, what))


def _projection(p, t):
    """The point of track t's centre line nearest to p."""
    ax, ay = t['a']
    dx, dy = t['b'][0] - ax, t['b'][1] - ay
    size = dx * dx + dy * dy
    u = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / size)) if size else 0.0
    return (ax + u * dx, ay + u * dy)


def _crossing(a, b):
    """Where the centre lines of two tracks cross, or None."""
    (x1, y1), (x2, y2), (x3, y3), (x4, y4) = a['a'], a['b'], b['a'], b['b']
    d = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
    if not d:
        return None
    u = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / d
    v = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / d
    return (x1 + u * (x2 - x1), y1 + u * (y2 - y1)) if 0 <= u <= 1 and 0 <= v <= 1 else None


def _bridge(bridge, layout):
    """The branch of a Bridge: a straight piece of its width on its track's layer, over that track's planes."""
    piece = dict(bridge.track, id=f'{bridge.track["id"]}~{bridge.a}', width=bridge.width)
    branch = _track(piece, bridge.p, bridge.q, layout)
    branch.a = bridge.a
    branch.what = [f'{bridge.what}: ' + branch.what[0].partition(' ')[2]]
    return branch


def _distance(p, t):
    return math.dist(p, _projection(p, t))


def _track_branches(data, splits, nodes, layout):
    """One branch per track piece (a track split where another ends on it)."""
    branches = []
    for t in data['tracks']:
        a, b = t['a'], t['b']
        cuts = sorted(splits.get(t['id'], []), key=lambda p: math.dist(a, p))
        points = [a, *cuts, b]
        for p, q in zip(points, points[1:]):
            if math.dist(p, q) <= 20:
                nodes.join(_point(t['layer'], p), _point(t['layer'], q))
                continue
            branches.append(_track(t, p, q, layout))
    return branches


def _track(t, p, q, layout):
    """The branch of one straight piece of track."""
    stack, layer, width = layout.stack, t['layer'], t['width'] * 1e-9
    length = math.dist(p, q) * 1e-9
    thickness = layout.geometry['copper_nm'][layer] * 1e-9
    ohms = track_resistance(layout.rho, length, width, thickness)
    above, below = t['planes']
    line = line_on(stack, layer, above, below, width * 1e3) if t.get('decided', True) else None
    name = f'track {layout.geometry["layers"][layer]} {length * 1e3:.2f} mm, {width * 1e3:.3g} mm wide'
    if line is not None and line.valid:
        plane = below if below is not None and (above is None or _nearer(stack, layer, below, above)) else above
        reference = (layout.geometry['reference'][plane], plane)
        return Branch(_point(layer, p), _point(layer, q), ohms, line.henries_per_m * length,
                      {reference: line.farads_per_m * length}, line.delay_s_per_m * length, [t['id']],
                      [f'{name} over {layout.geometry["layers"][plane]} ({line.z0:.0f} ohm)'],
                      length_m=length)  # fmt: skip
    why = line.reason if line is not None else 'zones not filled'
    return Branch(_point(layer, p), _point(layer, q), ohms, bar_inductance(length, width, thickness), {}, 0.0,
                  [t['id']], [f'{name}, no line ({why}): partial inductance estimated'], estimate=True,
                  length_m=length)  # fmt: skip


def _nearer(stack, layer, one, other):
    heights = layer_heights(stack)
    return abs(heights[one] - heights[layer]) <= abs(heights[other] - heights[layer])


def _via_branches(data, nodes, layout):
    """Per via, a branch between each pair of neighbouring copper layers it reaches: its R (the power audit's via
    bound, shared by height) and barrel inductance."""
    heights = layer_heights(layout.stack, layout.geometry)
    total = layout.geometry['board_thickness_nm'] * 1e-9
    branches = []
    for v in data['vias']:
        layers = sorted(v['layers'])
        drill, diameter = v['drill'] * 1e-9, v['diameter'] * 1e-9
        thickness = min(layout.geometry['copper_nm']) * 1e-9
        whole = via_resistance(layout.rho, total, drill, diameter, layout.plating_m, thickness, 0.1e-3)
        names = layout.geometry['layers']
        for top, bottom in zip(layers, layers[1:]):
            span = abs(heights[bottom] - heights[top])
            share = span / (heights[layers[-1]] - heights[layers[0]] or 1)
            branches.append(Branch(f'via:{v["id"]}:{top}', f'via:{v["id"]}:{bottom}', whole * share,
                                   via_inductance(span, drill / 2), {}, 0.0, [v['id']],
                                   [f'via {names[top]}-{names[bottom]} drill {drill * 1e3:.2f} mm'],
                                   estimate=True, length_m=span))  # fmt: skip
    return branches


def _rename(branch, nodes):
    branch.a, branch.b = nodes.find(branch.a), nodes.find(branch.b)
    return branch


def _opens(pads, zones, branches):
    """The groups of pads that no copper of the net joins, when there are more than one."""
    links = _Nodes()
    for b in branches:
        links.join(b.a, b.b)
    groups = defaultdict(list)
    for pad, node in sorted(pads.items()):
        groups[links.find(node)].append(pad)
    return sorted(groups.values()) if len(groups) > 1 else []


# ---- Part 3: merging series runs ----


def reduce(branches: Sequence[Branch], keep: set) -> list[Branch]:
    """Merge every pair of branches that meet at a node no other branch, pad or zone uses (a bend, a via end,
    a layer of a via with nothing else on it): R, L, delay and sources add, capacitances add per plane. Branches
    that start and end at one node (a loop of zero length) are dropped, and so are stubs that end at a node nothing
    else uses (the unused barrel of a through via below its last layer): no current flows in them."""
    branches = [b for b in branches if b.a != b.b]
    while True:
        at = defaultdict(list)
        for i, b in enumerate(branches):
            at[b.a].append(i)
            at[b.b].append(i)
        stub = next((used[0] for n, used in at.items() if len(used) == 1 and n not in keep), None)
        if stub is not None and not branches[stub].farads:
            branches = [x for k, x in enumerate(branches) if k != stub]
            continue
        node = next((n for n, used in at.items() if len(used) == 2 and n not in keep and used[0] != used[1]), None)
        if node is None:
            return branches
        i, j = at[node]
        one, two = branches[i], branches[j]
        a = one.b if one.a == node else one.a
        b = two.b if two.a == node else two.a
        farads = defaultdict(float)
        for k, v in [*one.farads.items(), *two.farads.items()]:
            farads[k] += v
        merged = Branch(a, b, one.ohms + two.ohms, one.henries + two.henries, dict(farads),
                        one.delay_s + two.delay_s, one.sources + two.sources, one.what + two.what,
                        one.estimate or two.estimate, one.length_m + two.length_m)  # fmt: skip
        branches = [x for k, x in enumerate(branches) if k not in (i, j)] + ([merged] if a != b else [])


def is_line(branch: Branch, edge_s: float) -> bool:
    """Whether a branch is written as a transmission line: one plane, line parameters, delay >= edge / 6."""
    return branch.z0 is not None and branch.delay_s >= edge_s / EDGE_SHARE


# ---- Part 4: estimates ----


def bar_inductance(length: float, width: float, thickness: float) -> float:
    """Partial self-inductance in H of a straight rectangular bar (Rosa 1908; Grover 1946, eq. for a bar):
    mu0 l / (2 pi) [ln(2 l / (w + t)) + 1/2 + 0.2235 (w + t) / l], for l longer than w + t (shorter: the first
    terms' limit). The current's return path is not known, so this is the bar's share of some loop, not a loop
    inductance: the row says it is an estimate."""
    a = width + thickness
    if length <= 0:
        return 0.0
    return MU0 * length / (2 * math.pi) * (math.log(2 * length / a) + 0.5 + 0.2235 * a / length) if length > a else (
        MU0 * length / (2 * math.pi) * 0.5
    )  # fmt: skip


def via_inductance(height: float, radius: float) -> float:
    """Barrel inductance in H of a via of the given height and radius (Goldfarb and Pucel 1991):
    mu0 / (2 pi) [h ln((h + sqrt(r^2 + h^2)) / r) + 1.5 (r - sqrt(r^2 + h^2))]."""
    if height <= 0 or radius <= 0:
        return 0.0
    root = math.sqrt(radius * radius + height * height)
    return MU0 / (2 * math.pi) * (height * math.log((height + root) / radius) + 1.5 * (radius - root))


def layer_heights(stack: Mapping[str, Any], geometry: Mapping[str, Any] | None = None) -> list[float]:
    """The depth in m of each copper layer's middle below the top surface, from the stackup's dielectrics and
    copper; spread evenly over the board thickness when the stackup states no dielectric thicknesses."""
    copper = [c * 1e-3 for c in stack['copper_mm']]
    gaps = [g * 1e-3 for g in stack.get('dielectric_mm') or []]
    if len(gaps) != len(copper) - 1:
        total = (geometry or {}).get('board_thickness_nm', 1.6e6) * 1e-9
        return [total * i / (len(copper) - 1) for i in range(len(copper))]
    depth, found = 0.0, []
    for i, c in enumerate(copper):
        found.append(depth + c / 2)
        depth += c + (gaps[i] if i < len(gaps) else 0.0)
    return found


def stack_problem(stack: Mapping[str, Any]) -> str:
    """'' when the stackup gives line parameters, else what it lacks (then lines over planes are estimated too)."""
    return missing(stack)


# ---- Part 5: the layout in a deck ----
#
# LayoutPlan is spice.Plan with the copper inserted: every pad of a net with copper becomes its own node, the parts
# attach at their pads, and the branches of the net join those nodes. A net is laid out when the circuit reaches it
# and the board has its copper, except where a source sits on it and the declaration does not say at which pin: a
# rail stated by net (m.rail(n['3V3'], ...)) or a driven or injected net without at=. Those stay one ideal node, and
# the notes say so; state the rail at its pin (m.rail('U2.5', 3.3)) or give at= to lay them out too.


class Unavailable(NamedTuple):
    """A layout that could not be read: its path, the board's hash if the file exists, and why."""

    path: Path
    sha256: str
    reason: str


def load(board: Path | str, stack: Report, **settings: Any) -> Layout | Unavailable:
    """Layout.load, or Unavailable with the reason (no KiCad, no saved board, a worker error)."""
    try:
        return Layout.load(board, stack, **settings)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        path = Path(board)
        try:
            sha = hashlib.sha256(find_board(path).read_bytes()).hexdigest()
        except OSError:
            sha = 'unread'
        return Unavailable(path, sha, f'the layout could not be read: {error}')


def layout_item(item: Report, layout: Layout | Unavailable) -> Report:
    """An expectation as evaluated on a layout: its row id names the layout and the board file's hash."""
    return dict(item, id=f'{item["id"]}:layout:{layout.sha256[:12]}')


class LayoutPlan(Plan):
    """The plan of one analysis with the saved board's copper inserted (see the banner above)."""

    def __init__(self, graph: Any, analysis: Report, nodes: Sequence[str], layout: Layout | Unavailable) -> None:
        self.layout, self.copper, self.rail_pins = layout, {}, {}
        super().__init__(graph, analysis, nodes)

    def _is_open(self, node):
        """A rail stated at a pin is fed at that pad: the copper separates the rest of the net from it."""
        return super()._is_open(node) or _fed_at_pin(self, node)

    def _before_writing(self):
        layout = self.layout
        if isinstance(layout, Unavailable):
            self.gaps.append(dict(reason=layout.reason))
            return
        layout.temperature_c = self.conditions['temperature_c']
        self.notes.append(f'layout: {layout.path.name} sha256 {layout.sha256[:12]}')
        sources = {n: (self.rail_names.get(n), 'rail') for n in self.rails}
        a = self.analysis
        for key in ('drive', 'inject'):
            if a.get(key):
                sources[a[key]] = (a.get('at'), 'source')
        for net in sorted(n for n in self.reached if n in self.graph.nodes and n not in self.graph.private):
            copper = layout.net(net)
            if copper is None:
                continue
            pin, kind = None, None
            if net in sources:
                pin, kind = self._pad_of(sources[net][0], net), sources[net][1]
                if pin is None:
                    self.notes.append(f'{net}: a source sits on it at no stated pin, so its copper is not laid out')
                    continue
            if pin is not None and pin not in copper.pads:
                self.gaps.append(dict(reason=f'{net}: the source pin {pin} has no pad of that net on the board'))
                continue
            if copper.opens:
                groups = '; '.join(', '.join(g) for g in copper.opens)
                self.gaps.append(dict(reason=f'{net} is not connected on the saved board: {groups}'))
                continue
            rail_pin = self._pad_of(self.rail_names.get(net), net) if net in self.rails else None
            if rail_pin is not None and rail_pin != pin:  # the rail enters at its own pin, the AC source at another
                if rail_pin not in copper.pads:
                    self.gaps.append(dict(reason=f'{net}: the rail pin {rail_pin} has no pad of that net on the board'))
                    continue
                self.rail_pins[net] = rail_pin
            self.copper[net] = (copper, pin, kind)
        if any(b.estimate for c, *_ in self.copper.values() for b in c.branches):
            self.notes.append('layout: some inductances are closed-form estimates (no plane under a track, vias)')
        self.notes.append('layout does not account for: ' + '; '.join(LIMITS))

    def _pad_of(self, name, net):
        return pad_of(self.graph, name, net)

    def terminal(self, node, part, pad):
        if node not in self.copper:
            return node
        copper = self.copper[node][0]
        key = f'{part}.{pad}'
        if key not in copper.pads:
            return self.source_node(node)
        return f'{node}~{copper.pads[key]}'

    def source_node(self, node):
        if node not in self.copper:
            return node
        copper, pin, _ = self.copper[node]
        return f'{node}~{copper.pads[pin]}' if pin else f'{node}~{min(copper.pads.values())}'

    def rail_node(self, node):
        if node in self.rail_pins and node in self.copper:
            return f'{node}~{self.copper[node][0].pads[self.rail_pins[node]]}'
        return self.source_node(node)

    def one_node(self, node):
        return node not in self.copper

    def probes(self, node):
        if node not in self.copper:
            return [('', node)]
        copper, pin, kind = self.copper[node]
        if kind == 'source':  # the impedance or gain at the pin where the source sits
            return [(pin, f'{node}~{copper.pads[pin]}')]
        return [(pad, f'{node}~{at}') for pad, at in sorted(copper.pads.items())]

    def _after_writing(self):
        edge = self._edge()
        for net, (copper, *_) in sorted(self.copper.items()):
            for k, branch in enumerate(copper.branches):
                self._branch(net, k, branch, edge)

    def _edge(self):
        """The fastest edge the analysis resolves, in s: 0.35 / stop_hz in an AC sweep; in a transient the fastest
        declared rise, but no faster than its time step (a step stimulus is an edge of one step); none at DC."""
        a = self.analysis
        if a['kind'] == 'ac':
            return 0.35 / a['stop_hz']
        if a['kind'] != 'transient':
            return math.inf
        step = a.get('step_s') or a['stop_s'] / 1000
        rises = [s['rise_s'] for s in a.get('stimuli', []) if s.get('rise_s')]
        return max(step, min(rises, default=step))

    def _reference(self, net, layer):
        """The node a capacitance to the plane of `net` on `layer` ends at; '0' when that net is not in the circuit."""
        if net in self.copper and layer in self.copper[net][0].zones:
            return f'{net}~{self.copper[net][0].zones[layer]}'
        if net in self.rails or net in self.reached:
            return self.source_node(net)
        self.notes.append(f'layout: capacitance to the {net} plane is written to ground: {net} is not in the circuit')
        return '0'

    def _branch(self, net, k, branch, edge):
        a, b, tag = f'{net}~{branch.a}', f'{net}~{branch.b}', f'{net}~{k}'
        refs = {key: self._reference(*key) for key in branch.farads}
        line = is_line(branch, edge)
        names = self.names

        def write(corner, refined):
            n = names
            middle = n.node(tag + '.r') if branch.henries or line else n.node(b)
            out = [f'{n.element("R", tag)} {n.node(a)} {middle} {_num(max(branch.ohms, COPPER_MIN))}']
            if line:
                ref = n.node(refs[next(iter(branch.farads))]) if refs[next(iter(branch.farads))] != '0' else '0'
                td = math.sqrt(branch.henries * sum(branch.farads.values()))
                out.append(f'{n.element("T", tag)} {middle} {ref} {n.node(b)} {ref} Z0={_num(branch.z0)} TD={_num(td)}')
                return out
            if branch.henries:
                out.append(f'{n.element("L", tag)} {middle} {n.node(b)} {_num(branch.henries)}')
            for key, farads in sorted(branch.farads.items(), key=str):
                ref = '0' if refs[key] == '0' else n.node(refs[key])
                for end, side in ((a, 'a'), (b, 'b')):
                    out.append(f'{n.element("C", f"{tag}.{side}.{key[1]}")} {n.node(end)} {ref} {_num(farads / 2)}')
            return out

        self.lines.append(((' copper', net, f'{k:05d}'), write))

    def evidence(self) -> Report:
        """What a layout row records about its layout: the board, its hash, the branches per net and the limits."""
        layout = self.layout
        if isinstance(layout, Unavailable):
            return dict(board=str(layout.path), sha256=layout.sha256, unavailable=layout.reason, limits=list(LIMITS))
        return dict(
            board=str(layout.path),
            sha256=layout.sha256,
            nets={
                net: dict(
                    source_pin=pin,
                    pads=dict(sorted(copper.pads.items())),
                    branches=[
                        dict(
                            a=b.a,
                            b=b.b,
                            ohms=b.ohms,
                            henries=b.henries,
                            farads=sum(b.farads.values()),
                            delay_s=b.delay_s,
                            line=is_line(b, self._edge()),
                            estimate=b.estimate,
                            sources=b.sources,
                            what=b.what,
                        )  # fmt: skip
                        for b in copper.branches
                    ],
                )
                for net, (copper, pin, _) in sorted(self.copper.items())
            },
            limits=list(LIMITS),
        )


def _fed_at_pin(plan: Plan, node: str) -> bool:
    """Whether a supply rail of the mode is stated at a pin ('U5.3') rather than by its net. A 0 V rail stated at
    a pin (ground at an IC's ground pin) is not followed: what else hangs on the return is not part of the question."""
    name = plan.rail_names.get(node)
    return bool(name) and name != node and '.' in name and plan.rails[node][0] != 0


def pad_of(graph: Any, name: str | None, net: str) -> str | None:
    """'REF.PAD' of a pin name stated for a source on `net` (a pad number or a role), None when it names no pin."""
    if not name or name == net or '.' not in name:
        return None
    check = graph.pin(name)
    if check.get('pads'):
        return f'{name.rpartition(".")[0]}.{check["pads"][0]}'
    return name


class ScaledLayoutPlan(LayoutPlan):
    """A LayoutPlan with some branches scaled, for the sensitivity of a layout row to its copper (feedback.py).
    scale: {'NET~K': (r, l, c)}, factors on the resistance, inductance and capacitance of branch K of NET (its index
    in NetCopper.branches); a line's delay follows sqrt(l c). Whether a branch is written as a line is decided on
    the branch as extracted, so a small step never changes the kind of element."""

    def __init__(self, graph: Any, analysis: Report, nodes: Sequence[str], layout: Layout, scale: Mapping) -> None:
        self.scale = dict(scale)
        super().__init__(graph, analysis, nodes, layout)

    def _branch(self, net, k, branch, edge):
        factors = self.scale.get(f'{net}~{k}')
        if factors is None:
            return super()._branch(net, k, branch, edge)
        r, l, c = factors
        scaled = Branch(branch.a, branch.b, branch.ohms * r, branch.henries * l,
                        {key: v * c for key, v in branch.farads.items()}, branch.delay_s * math.sqrt(l * c),
                        branch.sources, branch.what, branch.estimate, branch.length_m)  # fmt: skip
        line = is_line(branch, edge)
        super()._branch(net, k, scaled, edge if line == is_line(scaled, edge) else (0.0 if line else math.inf))


# ---- Part 6: the unknowns of a layout before there is one ----
#
# ParasiticPlan is spice.Plan with every pad of the nets the analysis reaches on its own node, joined to its net
# through a series resistance and inductance (both zero unless given), and with a capacitance from each net to the
# reference (the mode's 0 V rail). feedback.budgets() varies them to find how much copper each connection may have.
# It can also measure the current into chosen pins: a 0 V source in series with the pin and a current-controlled
# voltage source make the current, in A, a node voltage that is saved like any other.


class ParasiticPlan(Plan):
    """The plan of one analysis with unknown pad parasitics (see the banner above). values: {'L U1.1': H,
    'R U1.1': ohm, 'C 3V3': F}, missing keys are zero; currents: pins ('REF.PAD') whose current is measured
    (current_node gives the saved node)."""

    def __init__(
        self, graph: Any, analysis: Report, nodes: Sequence[str], values: Mapping | None = None, currents=()
    ) -> None:
        self.values, self.currents = dict(values or {}), set(currents)
        self.laid, self.pads, self.sources_at, self.rail_pins = set(), defaultdict(set), {}, {}
        super().__init__(graph, analysis, nodes)
        self.vectors = sorted(set(self.vectors))

    def _is_open(self, node):
        """A rail stated at a pin is fed at that pad: the unknowns of the other pads separate them from it."""
        return super()._is_open(node) or _fed_at_pin(self, node)

    def _before_writing(self):
        sources = {n: self.rail_names.get(n) for n in self.rails}
        a = self.analysis
        for key in ('drive', 'inject'):
            if a.get(key):
                sources[a[key]] = a.get('at')
        reference = self.reference()
        if reference is not None:  # the net capacitances end at it, so its source is written even when unreached
            self.reached.add(reference)
        for net in sorted(n for n in self.reached if n in self.graph.nodes and n not in self.graph.private):
            self.laid.add(net)
            pin = pad_of(self.graph, sources.get(net), net)
            if pin is not None:
                self.sources_at[net] = pin
                self.pads[net].add(pin)
            rail_pin = pad_of(self.graph, self.rail_names.get(net), net) if net in self.rails else None
            if rail_pin is not None and rail_pin != pin:
                self.rail_pins[net] = rail_pin
                self.pads[net].add(rail_pin)

    def terminal(self, node, part, pad):
        if node not in self.laid:
            return node
        key = f'{part}.{pad}'
        self.pads[node].add(key)
        return f'{node}~{key}' + ('~i' if key in self.currents else '')

    def source_node(self, node):
        if node in self.sources_at:
            return f'{node}~{self.sources_at[node]}'
        return node

    def rail_node(self, node):
        if node in self.rail_pins:
            return f'{node}~{self.rail_pins[node]}'
        return self.source_node(node)

    def one_node(self, node):
        return node not in self.laid

    def probes(self, node):
        if node not in self.laid:
            return [('', node)]
        if node in (self.analysis.get('inject'), self.analysis.get('drive')):  # measured where the source sits
            return (
                [(self.sources_at[node], f'{node}~{self.sources_at[node]}')]
                if node in self.sources_at
                else [('', node)]
            )
        return [(pad, f'{node}~{pad}') for pad in sorted(self.pads[node])] or [('', node)]

    def reference(self) -> str | None:
        """The net capacitances to the reference end at: the mode's first 0 V rail, else None (SPICE ground)."""
        return next((n for n in sorted(self.rails) if self.rails[n][0] == 0), None)

    def unknowns(self) -> list[tuple[str, str, str]]:
        """(key, kind, net) of every unknown this plan writes: L and R of each pad, C of each net but the reference."""
        found = [(f'{k} {pad}', k, net) for net in sorted(self.pads) for pad in sorted(self.pads[net]) for k in 'LR']
        ref = self.reference()
        return found + [(f'C {net}', 'C', net) for net in sorted(self.laid) if net != ref and net in self.pads]

    def current_node(self, pin: str) -> str:
        return f'I~{pin}'

    def _after_writing(self):
        ref = self.reference()
        for net in sorted(self.pads):
            for pad in sorted(self.pads[net]):
                self._pad(net, pad)
            if net != ref:
                self._net_capacitance(net, ref)
        self.vectors += [self.current_node(pin) for pin in sorted(self.currents)]

    def _pad(self, net, pad):
        r, l = self.values.get(f'R {pad}', 0.0), self.values.get(f'L {pad}', 0.0)
        names, node, tag = self.names, f'{net}~{pad}', f'{net}~{pad}'
        probed = pad in self.currents

        def write(corner, refined):
            n = names
            middle = n.node(tag + '.l') if l else n.node(net)
            out = [f'{n.element("R", tag)} {n.node(node)} {middle} {_num(max(r, COPPER_MIN))}']
            if l:
                out.append(f'{n.element("L", tag)} {middle} {n.node(net)} {_num(l)}')
            if probed:
                inner, sense = n.node(node + '~i'), n.node(f'I~{pad}')
                out += [f'{n.element("V", tag + ".i")} {n.node(node)} {inner} DC 0',
                        f'{n.element("H", tag + ".i")} {sense} 0 {n.element("V", tag + ".i")} 1']  # fmt: skip
            return out

        self.lines.append(((' pads', net, pad), write))

    def _net_capacitance(self, net, ref):
        farads = self.values.get(f'C {net}', 0.0)
        if not farads:
            return
        names, far = self.names, self.source_node(ref) if ref else '0'

        def write(corner, refined):
            end = '0' if far == '0' else names.node(far)
            return [f'{names.element("C", net + "~ref")} {names.node(net)} {end} {_num(farads)}']

        self.lines.append(((' pads', net, '~ref'), write))


# ---- Part 7: evaluating a board's analyses on a layout ----


def read_layout(board: Path | str, stackup: Report, intent: Mapping[str, Any]) -> Layout | Unavailable:
    """The copper of a saved board for `pcbdc sim --layout`: the materials of the board's stackup
    (Stackup.to_dict()) and the via plating of its power environment."""
    return load(board, stack_of(stackup), plating_m=plating(intent))


def evaluate_layout(design: Report, board: Path | str) -> list[Report]:
    """The layout rows of a compiled design's analyses on a saved board: what the run's opt-in stage (recipe
    layout_sim) records for a seed. Without ngspice, or without a readable layout, the rows are unverified."""
    from pcbdc.circuit import findings
    from pcbdc.circuit.analyses import simulating

    intent = json.loads(design.get('intent_json') or '{}')
    if not intent.get('circuit_analyses'):
        return []
    copper = load(board, intent['cross_section'], plating_m=plating(intent))
    with simulating(None, layout=copper):
        rows = findings(design)
    return [r for r in rows if 'analysis' in r['evidence']]


def plating(intent: Mapping[str, Any]) -> float:
    """Via plating in m: the board's power_environment(via_plating_mm=), else the power audit's default."""
    from pcbdc.annotations import DEFAULT_ENVIRONMENT

    environment = {**DEFAULT_ENVIRONMENT, **((intent.get('power') or {}).get('environment') or {})}
    return environment['via_plating_mm'] * 1e-3


# ---- Part 8: routed paths between pads ----
#
# A path is the shortest way through the copper of one net from one pad to another, by length (ties by resistance):
# the branches of the net's network in order, the nodes between them, and the planes it passes. Its length, series
# resistance and inductance are the sums along it. That is what the extraction can say soundly about one current
# path; parallel copper (a second track, a plane beside the track) would carry part of the current and is not
# counted, and a filled zone is one node, so the copper inside a plane is not measured: a path through a plane has
# its length, resistance and inductance up to the plane only, and says so (CopperPath.complete is False).

PATH_SCOPE = (
    'routed copper on the saved board, the shortest path by length: tracks along their centre lines, via barrels '
    'between the layers they join; DC resistance; inductance the sum of the pieces along the path (a track over a '
    "plane: the line's own loop inductance with that plane; without one, and a via: a closed-form partial estimate); "
    'parallel copper is not counted, and a filled zone is one node, so the copper inside a plane is not measured'
)
LOOP_SCOPE = (
    'the supply path and the return path, each measured as a routed path, their inductances added: no mutual '
    'inductance between them is subtracted and none within a path is added, so it is an estimate of the loop, not a '
    'field solution; a return through a plane is not measured, since the plane is one node: its spreading '
    'inductance and any detour around a gap or slot in it are not seen'
)


@dataclass
class CopperPath:
    """The copper along one path between pads a and b of a net: nodes from a to b, the branches between them in
    order, and the layers of the planes it passes through (whose copper it does not count)."""

    net: str
    a: str
    b: str
    nodes: list
    branches: list
    planes: list

    @property
    def length_m(self) -> float:
        return sum(b.length_m for b in self.branches)

    @property
    def ohms(self) -> float:
        return sum(b.ohms for b in self.branches)

    @property
    def henries(self) -> float:
        return sum(b.henries for b in self.branches)

    @property
    def estimate(self) -> bool:
        """Whether some inductance on it is a closed-form estimate (a via, a track without a plane)."""
        return any(b.estimate for b in self.branches)

    @property
    def complete(self) -> bool:
        """Whether every piece of the path is measured: it passes no plane."""
        return not self.planes

    def words(self) -> str:
        """'9.8 mm of copper from U1.1 to C2.1 on 3V3 (3 tracks, 1 via), 12.0 mohm, 6.10 nH'."""
        what = {(w.split(' ')[0], source) for b in self.branches for source, w in zip(b.sources, b.what)}
        counts = [(sum(kind == k for kind, _ in what), k) for k in ('track', 'via')]  # by object, not by piece
        pieces = ', '.join(f'{n} {k}{"s" * (n != 1)}' for n, k in counts if n)
        text = (
            f'{self.length_m * 1e3:.1f} mm of copper from {self.a} to {self.b} on {self.net}'
            + (f' ({pieces})' if pieces else '')
            + f', {self.ohms * 1e3:.1f} mohm, {self.henries * 1e9:.2f} nH'
        )
        if self.planes:
            text += f', through the {self.net} plane on {", ".join(self.planes)} (one node: not measured inside it)'
        return text

    def to_dict(self) -> Report:
        return dict(
            net=self.net, a=self.a, b=self.b, length_mm=self.length_m * 1e3, ohms=self.ohms, henries=self.henries,
            estimate=self.estimate, complete=self.complete, planes=list(self.planes), nodes=list(self.nodes),
            pieces=[dict(a=b.a, b=b.b, length_mm=b.length_m * 1e3, ohms=b.ohms, henries=b.henries,
                         sources=b.sources, what=b.what) for b in self.branches],
        )  # fmt: skip


def route(copper: NetCopper, a: str, b: str, layers: Sequence[str] = ()) -> CopperPath | None:
    """The shortest path by length (ties by resistance) through a net's copper from pad a to pad b ('REF.PAD'), or
    None when either pad is not on the net or no copper joins them. layers: the board's copper layer names, for the
    planes the path passes."""
    if a not in copper.pads or b not in copper.pads:
        return None
    start, goal = copper.pads[a], copper.pads[b]
    at = defaultdict(list)
    for i, branch in enumerate(copper.branches):
        at[branch.a].append(i)
        at[branch.b].append(i)
    best, back, queue = {start: (0.0, 0.0)}, {}, [(0.0, 0.0, start)]
    while queue:
        length, ohms, node = heapq.heappop(queue)
        if node == goal:
            break
        if (length, ohms) > best[node]:
            continue
        for i in at[node]:
            branch = copper.branches[i]
            other = branch.b if branch.a == node else branch.a
            cost = (length + branch.length_m, ohms + branch.ohms)
            if cost < best.get(other, (math.inf, math.inf)):
                best[other], back[other] = cost, (node, i)
                heapq.heappush(queue, (*cost, other))
    if goal not in best:
        return None
    nodes, branches = [goal], []
    while nodes[-1] != start:
        node, i = back[nodes[-1]]
        branches.append(copper.branches[i])
        nodes.append(node)
    nodes.reverse()
    branches.reverse()
    names = lambda layer: layers[layer] if layer < len(layers) else f'layer {layer}'
    planes = [names(layer) for node in nodes for layer, zone in sorted(copper.zones.items()) if zone == node]
    return CopperPath(copper.net, a, b, nodes, branches, planes)


class Gap(NamedTuple):
    """A connection that could not be measured: why, and whether that is a fact against the board ('fail': no
    copper joins the pads) or a limit of what can be read ('unverified')."""

    reason: str
    status: str


def measure(layout: Layout | Unavailable, net: str, a: str, b: str) -> CopperPath | Gap:
    """route() on a saved board's net, or the Gap that says why there is no path."""
    if isinstance(layout, Unavailable):
        return Gap(layout.reason, 'unverified')
    copper = layout.net(net)
    if copper is None or a not in copper.pads or b not in copper.pads:
        return Gap(f'{a} or {b} has no pad of {net} on the saved board', 'unverified')
    found = route(copper, a, b, layout.geometry['layers'])
    if found is None:
        return Gap(f'no copper of {net} joins {a} and {b} on the saved board', 'fail')
    return found


# ---- Part 9: datasheet needs judged by their copper ----
#
# For every pair circuit/support.bind made (a pad of a need and its provider), support_paths measures the copper
# between them on the saved board: the supply side (the pad to the provider's pad on its net; a series part on both
# sides), and for loop_nh the return (the provider's other pad to the need's return pad). Needs with path_mm or
# loop_nh get rows for their declared routed-path requirements; every pair gets a measurement beside its pad
# distance, without a judgement where no limit is stated.


def support_paths(design: Report, board: Path | str, layout: Layout | Unavailable | None = None) -> Report:
    """{rows, measured} of a compiled design's bound datasheet-need pairs on a saved board. rows: one per declared
    routed-path requirement ({id, cls, text, check, status, reason, evidence}); measured: one per pair, keyed by its
    pin-proximity id ({id, pin, provider, text, paths}). The copper is read once (Layout.load, cached)."""
    intent = json.loads(design.get('intent_json') or '{}')
    items = [item for item in intent.get('circuit_support', ()) if item.get('bound')]
    every = {item['id']: item for item in items}
    if not items:
        return dict(rows=[], measured=[])
    if layout is None:
        layout = load(board, cross_section(design, intent), plating_m=plating(intent))
    nets = pad_nets(design)
    declared = {r['id']: r for r in intent.get('requirements', [])}
    rows, measured = [], []
    for item in items:
        for pin, provider in sorted(item['bound'].items()):
            rid = f'{item["id"]}@{pin.rpartition(".")[2]}'
            sides = connections(item, pin, provider, nets, every)
            found = {side: _side(layout, nets, ends) for side, ends in sides.items()}
            shown = {side: path for side, path in found.items() if side != 'return'}
            measured.append(dict(id=rid, pin=pin, provider=provider, text=_words(shown),
                                 paths={side: _plain(path) for side, path in shown.items()}))  # fmt: skip
            for key, suffix in (('path_mm', 'path'), ('loop_nh', 'loop')):
                if key in item and f'{rid}:{suffix}' in declared:
                    rows.append(_limit_row(declared[f'{rid}:{suffix}'], key, item, pin, provider, found, layout))
    return dict(rows=rows, measured=measured)


def cross_section(design: Report, intent: Mapping[str, Any]) -> Report:
    """The stackup materials of a compiled design. The compiler writes them (intent['cross_section']) only for a
    board with impedance or analysis declarations; any other board gives its copper layers and the dielectric
    thicknesses it stated, with no permittivity: copper is still measured, and what needs line parameters says so
    (stack_problem)."""
    if intent.get('cross_section'):
        return intent['cross_section']
    gaps = (intent.get('stackup') or {}).get('dielectric_nm') or []
    return dict(
        layers=[layer['name'] for layer in design['layers']],
        copper_mm=[layer['copper_thickness_nm'] / 1e6 for layer in design['layers']],
        dielectric_mm=[gap / 1e6 for gap in gaps],
        dielectric_er=None,
        mask=None,
        mask_er_stated=False,
    )


def pad_nets(design: Report) -> dict[str, str]:
    """{REF.PAD: net name} of a compiled design's pads on a net."""
    refs = [c['reference'] for c in design['components']]
    names = [n['name'] for n in design['nets']]
    return {f'{refs[p["component"]]}.{p["number"]}': names[p['net']] for p in design['pads'] if p['net'] >= 0}


def connections(
    item: Mapping[str, Any],
    pin: str,
    provider: str,
    nets: Mapping[str, str],
    items: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, tuple[str, str, str | None]]:
    """{side: (net, pad a, pad b or None)} of a bound pair: 'supply' from the pin to the provider's pad on the pin's
    net (series: 'a' that, and 'b' from the provider's pad on the net of `to` to `to`), and with loop_nh 'return'
    from the provider's pad on the return pad's net to that pad. None where the provider has no pad on that net.

    A bypass need stated beside= another need's provider (an output capacitor beside the inductor) whose provider
    has no pad on the pin's net (the pin senses it through a net tie) is measured where its pad distance is: from
    that provider's pad on the capacitor's net. items: the board's needs by id, to find it."""

    def pad_on(net, ref=provider):
        return min((p for p, n in nets.items() if n == net and p.rpartition('.')[0] == ref), default=None)

    def side(net, device_pad, outward):
        return (net, device_pad, pad_on(net)) if outward else (net, pad_on(net), device_pad)

    if item['what'] == 'series':
        return dict(a=side(nets.get(pin), pin, True), b=side(nets.get(item['to']), item['to'], False))
    found = dict(supply=side(nets.get(pin), pin, True))
    other = (items or {}).get(f'circuit:support:{item["ref"]}:{item.get("beside")}') or {}
    anchors = sorted(set((other.get('bound') or {}).values()))
    if found['supply'][2] is None and len(anchors) == 1:
        own = {nets.get(p) for p in nets if p.rpartition('.')[0] == provider} - {nets.get(item['to'])}
        anchor = pad_on(next(iter(own)), anchors[0]) if len(own) == 1 else None
        if anchor is not None:
            found['supply'] = side(next(iter(own)), anchor, True)
    if 'loop_nh' in item:
        found['return'] = side(nets.get(item['returns']), item['returns'], False)
    return found


def _side(layout, nets, ends):
    net, a, b = ends
    if net is None:
        return Gap(f'{a or b} is on no net', 'unverified')
    if a is None or b is None:
        pad = a or b
        return Gap(
            f'the provider has no pad on {net}, the net of {pad}: they meet through a zero-ohm part (a net tie, a 0R), '
            'and a path through a part is not measured',
            'unverified',
        )
    return measure(layout, net, a, b)


def _plain(path):
    return path.to_dict() if isinstance(path, CopperPath) else dict(status=path.status, reason=path.reason)


def _words(found):
    return '; '.join(p.words() if isinstance(p, CopperPath) else f'not measured: {p.reason}' for p in found.values())


def _limit_row(requirement, key, item, pin, provider, found, layout):
    """The row of one routed-path requirement: fail where the copper is open or the measured part already exceeds
    the limit, unverified where it cannot be read or runs through a plane, pass where all of it is measured."""
    sides = [s for s in found if s != 'return'] if key == 'path_mm' else ['supply', 'return']
    limit, scope = item[key], PATH_SCOPE if key == 'path_mm' else LOOP_SCOPE
    evidence = dict(need=item['name'], pin=pin, provider=provider, limit=limit, unit='mm' if key == 'path_mm' else 'nH',
                    paths={s: _plain(found[s]) for s in sides}, board=str(layout.path), sha256=layout.sha256,
                    scope=scope)  # fmt: skip
    row = dict(id=requirement['id'], cls=requirement['cls'], text=requirement['text'], check='routed-path',
               evidence=evidence)  # fmt: skip
    gaps = [found[s] for s in sides if isinstance(found[s], Gap)]
    if gaps:
        status = 'fail' if any(g.status == 'fail' for g in gaps) else 'unverified'
        return dict(row, status=status, reason='; '.join(g.reason for g in gaps) + f' ({scope})')
    paths = [found[s] for s in sides]
    words = '; '.join(p.words() for p in paths)
    if key == 'path_mm':
        value, said = max(p.length_m for p in paths) * 1e3, f'{max(p.length_m for p in paths) * 1e3:.1f} mm'
    else:
        value = sum(p.henries for p in paths) * 1e9
        said = f'{value:.2f} nH' + (' (estimate)' if any(p.estimate for p in paths) else '')
    evidence['value'] = value
    lacking = stack_problem(layout.stack)
    if value > limit * (1 + 1e-9):
        status, verdict = 'fail', f'{said}, limit {limit:g}'
        if not all(p.complete for p in paths):
            verdict += ': at least that much, the copper inside a plane on the way is not counted'
    elif lacking:
        status, verdict = 'unverified', f'{said} against {limit:g}, but {lacking}'
    elif not all(p.complete for p in paths):
        status = 'unverified'
        verdict = (
            f'{said} up to the plane, limit {limit:g}: the copper inside the plane is not measured (one node in the '
            'extraction); judging it needs the spreading in the plane and its gaps, which the extraction does not model'
        )
    else:
        status, verdict = 'pass', f'{said}, limit {limit:g}'
    return dict(row, status=status, reason=f'{verdict}; {words} ({scope})')
