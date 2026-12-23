# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Measurements on the saved board that KiCad's design rule check does not make, apart from the power audit.

KiCad says whether the board is connected and legal. The audits here answer further questions about the
copper that was actually saved; the currents and voltage drops of the power tree are in power_audit.py.

  audit_power_widths, audit_power_width_currents, audit_diff_pairs, audit_net_classes,
  audit_signal_paths,              A signal end to end through its series parts.
  audit_plane_paths,               The vias and copper that take a pad to its plane.
  audit_sense_taps,                Where a sense track joins the copper it is to measure.
  audit_net_keepouts,              Copper of chosen nets in the regions they are kept out of.
  open_vias_in_paste,              Vias that would drain the solder of a pad.
  audit_reference_continuity,      Width share of power nets, skew and coupling of differential pairs, the
  audit_impedances                 copper of classified critical nets (length, area, vias, layers, distance),
                                   how much of a net runs without a reference plane next to it, and how much
                                   of it has its declared impedance (formulas in transmission.py).
  build_ledger, audit_ledger       Advisory: one row per pad saying what is known about reaching it.
  advise                           Advisory: open connections on pins that could be swapped logically.
  kicad_id                         The id an exported object carries in the saved KiCad file.

    from pcbdc.audits import pair_metrics

    pair_metrics(a_segments, b_segments, gap_nm)    # lengths, skew and uncoupled length of a pair

This file is used from two Python interpreters. `kicad_worker.py` imports it by its bare name under KiCad's
own Python, where only the standard library and `pcbnew` exist, so nothing else is imported at module level:
other modules of this package are imported only inside the ledger functions, which the worker does not call, and
transmission.py (standard library only) by its bare name inside audit_impedances.

Parts
  1. Shared KiCad helper: kicad_id
  1b. Light branches of power nets: light_pads, light_track
  2. Copper audits: widths, differential pairs, critical net classes, signal paths, pads to
     their planes, sense taps, regions kept free of nets, vias in paste, reference planes, impedance
  3. Access ledger (advisory): build_ledger, audit_ledger
  4. Pin-swap advisory: advise
  5. Route quality of power nets: route_quality
  6. The same measure from a saved board's text: read_board_text
"""

from __future__ import annotations

import json
import math
import re
import statistics
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from typing import Any, Optional

    from pcbdc.board import Report
    from pcbdc.compiler import Design

    Segment = Sequence[float]  # a track (x1, y1, x2, y2, width_nm, layer index), nm
    Tracks = Mapping[str, Sequence[Segment]]  # the segments of each net, by net name
    Covered = Callable[..., Optional[bool]]  # covered(layer, x, y): over a reference zone; None: unknown

# ---- Part 1: shared KiCad helper ----


def kicad_id(board_name: str, identity: str) -> str:
    """The UUID that a pad, footprint or guide of this board carries in the saved KiCad file, as text.

    The export derives every id from the board's name and the object's identity in the design, so the same
    design always saves the same file and a saved object can be traced back. The fixed prefix is part of
    every exported board; changing it would change all ids."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'pcbdc:' + board_name + '/' + identity))


# ---- Part 1b: light branches ----
#
# A rail that is 1 mm wide for its load does not need 1 mm to a pull-up or an LED's series resistor. light_pads says
# which pads those are, from the design alone; light_track finds the copper that serves only them. The planner lays
# that copper narrow (RAIL_LIGHT_PADS), so the width audit and route_quality do not count it as a neck.

LIGHT_SHARE = 0.1  # a pad carrying less than this share of its net's root current is light


def light_pads(design: Design) -> list[Report]:
    """The pads of power nets (preferred width above width) that carry almost no current: a pull-up or an LED's
    series resistor on a 1 mm rail. Decided only from what the design states: a pad whose branch current
    (Net.branches, from the power tree) is below LIGHT_SHARE of the net's root current, or, without a stated
    current, a pad of a part whose declared device model (Board.device) is a resistor. A pad with neither keeps the
    wide track (capacitors, unknown parts), and so does every pad of a part that has two or more pads on the net
    (a connector's parallel pins share the current, whatever the power tree states for each).
    Returns [{pad, ref, pin, net, amps, root_amps, reason}] by pad index."""
    devices = json.loads(design.get('intent_json') or '{}').get('circuit_devices') or {}
    nets = design['nets']
    stated = {}  # pad -> its stated branch current (max over modes)
    root = {}  # net -> its root current
    for n, net in enumerate(nets):
        branches = net.get('branches') or []
        for item in branches:
            stated[item['pad']] = max(item['amps'] or [0.0])
        entry = [i for i in branches if i['pad'] == net.get('branch_root')] or [i for i in branches if i.get('entry')]
        if entry:
            root[n] = max(max(i['amps'] or [0.0]) for i in entry)
    rows = []
    pads = design.get('pads') or []
    shared = Counter((pad['component'], pad['net']) for pad in pads)  # pads of one part on one net
    for p, pad in enumerate(pads):
        n = pad['net']
        if n < 0 or (nets[n].get('preferred_width_nm') or 0) <= (nets[n].get('width_nm') or 0):
            continue
        if p == nets[n].get('branch_root') or shared[(pad['component'], n)] > 1:
            continue
        ref = design['components'][pad['component']]['reference']
        row = dict(pad=p, ref=ref, pin=pad['number'], net=nets[n]['name'], amps=stated.get(p), root_amps=root.get(n))
        if p in stated:
            if root.get(n) and stated[p] < LIGHT_SHARE * root[n]:
                rows.append(dict(row, reason=f'stated {stated[p]:g} A < {LIGHT_SHARE:.0%} of the root {root[n]:g} A'))
        elif (devices.get(ref) or {}).get('kind') == 'resistor':
            rows.append(dict(row, reason='no stated current; declared device model is a resistor'))
    return rows


def light_track(
    segments: Sequence[Segment],
    pads: Sequence[Mapping[str, Any]],
    vias: Sequence[tuple[float, float]],
    light: Collection[tuple[str, str]],
) -> tuple[list[Segment], list[Segment]]:
    """(counted, light) pieces of one net's track: light is the copper that serves only light pads.

    `pads` are the net's own pads (component, number, x, y, w, h), `vias` its via positions, `light` the
    (reference, pin) of its light pads. The track is cut where another track ends on it and where it passes a pad;
    then every free end that is not at another pad is pruned back to the first junction. A pruned branch is light
    only if it reaches a light pad: a dangling stub still counts. So does everything the shape does not settle: a
    loop, and a via without track on a second layer (the net goes on in a plane there)."""
    if not light or not segments:
        return list(segments), []
    pieces, ends = _cut_track(segments, pads, vias)
    heavy = {('pad', i) for i, p in enumerate(pads) if (p['component'], p.get('number')) not in light}
    lights = {('pad', i) for i in range(len(pads))} - heavy
    layers = defaultdict(set)
    for piece, nodes in zip(pieces, ends):
        for node in nodes:
            layers[node].add(piece[5])
    heavy |= {node for node in layers if node[0] == 'via' and len(layers[node]) < 2}
    # A jog inside the width of its own track starts and ends on one node: no edge, it goes with that node.
    jogs = {i for i, (a, b) in enumerate(ends) if a == b}
    alive, at = set(range(len(pieces))) - jogs, defaultdict(set)
    for i in alive:
        for node in ends[i]:
            at[node].add(i)
    todo = [node for node in at if node not in heavy]
    while todo:
        node = todo.pop()
        live = at[node] & alive
        if node in heavy or len(live) != 1:
            continue
        i = live.pop()
        alive.discard(i)
        todo += [other for other in ends[i] if other != node]
    # Pruned pieces that touch form one branch, up to the junction with counted track or a heavy node.
    kept = {node for i in alive for node in ends[i]} | heavy
    reached, todo = set(), [node for node in lights if node not in kept]
    seen = set(todo)
    while todo:
        for i in at[todo.pop()] - alive - reached:
            reached.add(i)
            fresh = [n for n in ends[i] if n not in kept and n not in seen]
            seen.update(fresh)
            todo += fresh
    reached |= {i for i in jogs if ends[i][0] in seen}
    return [p for i, p in enumerate(pieces) if i not in reached], [pieces[i] for i in sorted(reached)]


def light_pins(design: Design) -> dict[str, set[tuple[str, str]]]:
    """{net name: {(reference, pin)}} of light_pads."""
    pins = defaultdict(set)
    for row in light_pads(design):
        pins[row['net']].add((row['ref'], row['pin']))
    return pins


def split_light(name, preferred_nm, tracks, pads, vias, light) -> tuple[list[Segment], list[Segment]]:
    """(counted, spared) track of net `name`: spared is what light_track finds, below the preferred width."""
    segments = tracks.get(name, ())
    if not light.get(name):
        return list(segments), []
    own = [p for p in pads if p['net'] == name]
    counted, found = light_track(segments, own, (vias or {}).get(name, ()), light[name])
    return counted + [s for s in found if s[4] >= preferred_nm], [s for s in found if s[4] < preferred_nm]


def _cut_track(segments, pads, vias):
    """The segments cut at every pad, via and track end they pass, and the two graph nodes of each piece: ('pad', i),
    ('via', i) or ('xy', x, y, layer), rounded to 1 um. A pad or via is one node on every layer."""

    def node_at(x, y, layer):
        for i, p in enumerate(pads):
            if abs(x - p['x']) <= p['w'] / 2 and abs(y - p['y']) <= p['h'] / 2:
                return ('pad', i)
        for i, (vx, vy) in enumerate(vias):
            if math.hypot(x - vx, y - vy) <= 1e3:
                return ('via', i)
        return ('xy', round(x, -3), round(y, -3), layer)

    tips = {(x, y, s[5]) for s in segments for x, y in (s[:2], s[2:4])}
    pieces, ends = [], []
    for s in segments:
        x1, y1, x2, y2, width, layer = s
        length = segment_length(s)
        cuts = {0.0, 1.0}
        if length:
            along = lambda x, y: ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / length**2
            for x, y in [(x, y) for x, y, on in tips if on == layer] + list(vias):
                t = along(x, y)
                # Copper overlap is contact: a track that ends inside this one's width joins it there.
                if 0 < t < 1 and math.hypot(x1 + t * (x2 - x1) - x, y1 + t * (y2 - y1) - y) <= width / 2:
                    cuts.add(t)
            for p in pads:
                t = min(1.0, max(0.0, along(p['x'], p['y'])))
                x, y = x1 + t * (x2 - x1), y1 + t * (y2 - y1)
                if abs(x - p['x']) <= p['w'] / 2 and abs(y - p['y']) <= p['h'] / 2:
                    cuts.add(t)
        marks = sorted(cuts)
        for a, b in zip(marks, marks[1:]):
            piece = (x1 + a * (x2 - x1), y1 + a * (y2 - y1), x1 + b * (x2 - x1), y1 + b * (y2 - y1), width, layer)
            pieces.append(piece if len(marks) > 2 else s)
            ends.append([node_at(*piece[:2], layer), node_at(*piece[2:4], layer)])
    return pieces, _joined(pieces, ends)


def _joined(pieces, ends):
    """The nodes of _cut_track with every bare end that lies in the width of another track moved onto that track's
    nearest node: a branch often ends beside the trunk's centre line, not on it."""
    alias = {}

    def find(node):
        while node in alias:
            node = alias[node]
        return node

    for piece, nodes in zip(pieces, ends):
        for node in nodes:
            if node[0] != 'xy':
                continue
            for other, theirs in zip(pieces, ends):
                if other[5] != node[3] or node in theirs:
                    continue
                for k, end in enumerate(theirs):
                    if math.hypot(node[1] - other[2 * k], node[2] - other[2 * k + 1]) <= other[4] / 2:
                        a, b = find(node), find(end)
                        if a != b:
                            alias[a if a[0] == 'xy' else b] = b if a[0] == 'xy' else a
                        break
    return [[find(n) for n in nodes] for nodes in ends]


# ---- Part 2: copper audits ----
#
# Checks of the saved tracks for the board's power_width, diff_pair, reference_continuity and impedance declarations.
# They need no pcbnew: the worker extracts {net name: [segment]} from the saved board, with
# segment = (x1, y1, x2, y2, width_nm, layer_index) and arcs along their chord, and a function
# covered(layer, x, y) over the filled reference zones, and passes them in.


def audit_power_widths(
    design: Design,
    tracks: Tracks,
    segment_currents: Iterable[Mapping[str, Any]] | None = None,
    pads: Sequence[Mapping[str, Any]] = (),
    vias: Mapping[str, Sequence[tuple[float, float]]] | None = None,
) -> list[Report]:
    """power_width rows. Pass/fail stays on the preferred-width share; the current-based share
    (current_width_share, from the power audit's segment_currents) is added for comparison and is
    judged by the separate power-width-current requirement (audit_power_width_currents).

    With the board's `pads` and `vias` (as for route_quality), narrow track that serves only light pads
    (light_pads, light_track) is left out of the share and reported as `light_nm`. Wide track is always
    counted, so a branch laid wide never lowers a share."""
    items = json.loads(design['intent_json']).get('power_widths', [])
    if not items:
        return []
    preferred = {n['name']: n.get('preferred_width_nm') for n in design['nets']}
    index = segment_index(segment_currents) if segment_currents is not None else None
    light = light_pins(design) if pads else {}
    rows = []
    for item in items:
        width = preferred.get(item['net']) or 0
        counted, spared = split_light(item['net'], width, tracks, pads, vias, light)
        fraction, total, wide = width_fraction(counted, width)
        rows.append(
            dict(
                item,
                preferred_width_nm=preferred.get(item['net']),
                total_nm=total,
                wide_nm=wide,
                fraction=fraction,
                status='unverified' if fraction is None else 'pass' if fraction >= item['min_fraction'] else 'fail',
                scope='Saved track length at or above the preferred width; pours and pads excluded',
                **(
                    dict(
                        light_nm=sum(segment_length(s) for s in spared),
                        light_pads=sorted('.'.join(pin) for pin in light[item['net']]),
                    )
                    if spared
                    else {}
                ),
                **(
                    {}
                    if index is None
                    else current_width_share(tracks.get(item['net'], []), index.get(item['net'], {}))
                ),
            )
        )
    return rows


def audit_power_width_currents(
    design: Design, tracks: Tracks, segment_currents: Iterable[Mapping[str, Any]] | None = None
) -> list[Report]:
    """power_width_current rows: share of a net's on-path track length at or above the width its own
    carried current requires on its layer (IPC-2221 inverse, trunk/branch summed current)."""
    items = json.loads(design['intent_json']).get('power_width_currents', [])
    if not items:
        return []
    index = segment_index(segment_currents) if segment_currents is not None else None
    rows = []
    for item in items:
        share = (
            current_width_share(tracks.get(item['net'], []), index.get(item['net'], {}))
            if index is not None
            else dict(current_fraction=None)
        )
        fraction = share['current_fraction']
        rows.append(
            dict(
                item,
                **share,
                total_nm=sum(segment_length(s) for s in tracks.get(item['net'], [])),
                status='unverified' if fraction is None else 'pass' if fraction >= item['min_fraction'] else 'fail',
                scope=(
                    'On-path track length at or above the width its carried current needs (power audit); off-path '
                    'segments and pours excluded'
                ),
            )
        )
    return rows


def audit_diff_pairs(design: Design, tracks: Tracks) -> list[Report]:
    """diff_pair rows: length skew of the two nets and how much of each runs away from its partner."""
    items = json.loads(design['intent_json']).get('diff_pairs', [])
    if not items:
        return []
    rows = []
    for item in items:
        a, b = tracks.get(item['a'], []), tracks.get(item['b'], [])
        if not a or not b:
            rows.append(dict(item, status='unverified', scope='No saved tracks for one or both nets'))
            continue
        m = pair_metrics(a, b, item['gap_nm'])
        ok = (
            m['skew_nm'] <= item['max_skew_nm']
            and max(m['uncoupled_a_nm'], m['uncoupled_b_nm']) <= item['max_uncoupled_nm']
        )
        rows.append(
            dict(
                item,
                **m,
                status='pass' if ok else 'fail',
                scope='Saved track lengths and same-layer midpoint spacing; not impedance or via-stub qualification',
            )
        )
    return rows


def audit_net_classes(
    design: Design,
    tracks: Tracks,
    vias: Mapping[str, Sequence[tuple[float, float]]],
    zones: Sequence[Mapping[str, Any]] = (),
) -> list[Report]:
    """net_class rows: total track length, track area (length x width), vias, layers used and the least
    same-layer edge distance to each `away_from` net, against the class's limits. A filled zone of the net (or,
    for a distance, of the other net) holds copper this does not measure: a measured excess still fails, and
    the row is otherwise unverified."""
    items = json.loads(design['intent_json']).get('critical_nets', [])
    if not items:
        return []
    names = [layer['name'] for layer in design['layers']]
    poured = defaultdict(set)  # net -> layers where it has filled zone copper
    for z in zones:
        if z.get('filled_regions'):
            poured[z['net']].add(names[z['layer']])
    rows = []
    for item in items:
        m = _net_class_measures(item, tracks, vias, names, poured)
        excess = _net_class_excess(item, m, names)
        net = item['net']
        unmeasured = [n for n in (net, *item.get('away_from_nm', {})) if n in poured]
        if excess:
            status, scope = 'fail', '; '.join(excess)
        elif not tracks.get(net) and not m['vias']:
            status, scope = 'unverified', f'No saved tracks or vias on {net}'
        elif unmeasured:
            status, scope = 'unverified', f'Filled zone copper of {", ".join(unmeasured)} is not measured'
        else:
            status, scope = 'pass', 'Saved tracks and vias of the net'
        rows.append(dict(item, **m, status=status, scope=scope))
    return rows


def _net_class_measures(item, tracks, vias, names, poured) -> Report:
    own = tracks.get(item['net'], [])
    used = {names[s[5]] for s in own} | poured.get(item['net'], set())
    m = dict(
        length_nm=round(sum(segment_length(s) for s in own)),
        area_mm2=round(sum(segment_length(s) * s[4] for s in own) / 1e12, 3),
        vias=len(vias.get(item['net'], ())),
        used_layers=sorted(used, key=names.index),
        nearest_nm={other: _nearest(own, tracks.get(other, [])) for other in item.get('away_from_nm', {})},
    )
    if item.get('pair'):
        m['pair_vias'] = len(vias.get(item['pair'], ()))
    return m


def _net_class_excess(item, m, names) -> list[str]:
    """What the measured copper exceeds, one phrase per limit."""
    out = []
    if 'max_length_nm' in item and m['length_nm'] > item['max_length_nm']:
        out.append(f'length {m["length_nm"] / 1e6:.2f} mm > {item["max_length_nm"] / 1e6:g} mm')
    if 'max_area_mm2' in item and m['area_mm2'] > item['max_area_mm2']:
        out.append(f'area {m["area_mm2"]:.2f} mm2 > {item["max_area_mm2"]:g} mm2')
    if 'max_vias' in item and m['vias'] > item['max_vias']:
        out.append(f'{m["vias"]} vias > {item["max_vias"]}')
    outside = [layer for layer in m['used_layers'] if layer not in item.get('layers', names)]
    if outside:
        out.append(f'copper on {",".join(outside)}, outside {",".join(item["layers"])}')
    for other, gap in m['nearest_nm'].items():
        if gap is not None and gap < item['away_from_nm'][other]:
            out.append(f'{gap / 1e6:.2f} mm from {other} < {item["away_from_nm"][other] / 1e6:g} mm')
    if item.get('pair') and m['vias'] != m['pair_vias']:
        out.append(f'{m["vias"]} vias against {m["pair_vias"]} on {item["pair"]}')
    return out


def audit_signal_paths(
    design: Design,
    tracks: Tracks,
    vias: Mapping[str, Sequence[tuple[float, float]]],
    pads: Sequence[Mapping[str, Any]],
    zones: Sequence[Mapping[str, Any]] = (),
) -> list[Report]:
    """signal_path rows: the tracks and vias of every net between a driver and a receiver taken together, against the
    limits of the path, its stubs (track ends that touch nothing) and, for a pair, the other path. `net` names the
    path, so that the row reads like one of audit_net_classes in every table."""
    items = json.loads(design['intent_json']).get('signal_paths', [])
    if not items:
        return []
    names = [layer['name'] for layer in design['layers']]
    poured = {z['net'] for z in zones if z.get('filled_regions')}
    measures = {item['name']: _signal_path_measures(item, tracks, vias, pads, names) for item in items}
    rows = []
    for item in items:
        m = dict(measures[item['name']])
        bare = [leg['net'] for leg in m['legs'] if not leg['length_nm'] and not leg['vias']]
        excess = _net_class_excess(dict(item, pair=None), m, names)
        for x, y, layer, net in m['stubs']:
            excess.append(f'a track of {net} ends on nothing at ({x / 1e6:.2f}, {y / 1e6:.2f}) on {layer}')
        if item.get('pair'):
            other = measures[item['pair']]
            m.update(pair_vias=other['vias'], skew_nm=abs(m['length_nm'] - other['length_nm']))
            if m['vias'] != other['vias']:
                excess.append(f'{m["vias"]} vias against {other["vias"]} on {item["pair"]}')
            if m['skew_nm'] > item.get('max_skew_nm', math.inf):
                excess.append(f'skew {m["skew_nm"] / 1e6:.2f} mm > {item["max_skew_nm"] / 1e6:g} mm')
        unmeasured = [net for net in item['nets'] if net in poured]
        if excess:
            status, scope = 'fail', '; '.join(excess)
        elif bare or unmeasured:
            status = 'unverified'
            scope = (f'No saved tracks or vias on {", ".join(bare)}' if bare else
                     f'Filled zone copper of {", ".join(unmeasured)} is not measured')  # fmt: skip
        else:
            status, scope = 'pass', 'Saved tracks and vias of every net on the path'
        rows.append(dict(item, **m, net=item['name'], kind='path', status=status, scope=scope))
    return rows


def _signal_path_measures(item, tracks, vias, pads, names) -> Report:
    legs, stubs, area = [], [], 0.0
    for net in item['nets']:
        own, drops = tracks.get(net, []), vias.get(net, ())
        legs.append(dict(net=net, length_nm=round(sum(segment_length(s) for s in own)), vias=len(drops),
                         layers=sorted({names[s[5]] for s in own}, key=names.index)))  # fmt: skip
        area += sum(segment_length(s) * s[4] for s in own) / 1e12
        stubs += [
            [x, y, names[layer], net] for x, y, layer in loose_ends(own, drops, [p for p in pads if p['net'] == net])
        ]
    return dict(
        legs=legs,
        stubs=stubs,
        length_nm=sum(leg['length_nm'] for leg in legs),
        area_mm2=round(area, 3),
        vias=sum(leg['vias'] for leg in legs),
        used_layers=sorted({layer for leg in legs for layer in leg['layers']}, key=names.index),
        nearest_nm={},
    )


VIA_REACH_NM = 150_000  # a track end this close to a via's centre is on its pad (the smallest via pad is 0.3 mm)


def loose_ends(
    segments: Sequence[Segment], vias: Sequence[tuple[float, float]], pads: Sequence[Mapping[str, Any]]
) -> list[tuple[float, float, int]]:
    """The ends (x, y, layer index) of one net's tracks that touch no pad, via or other track of the net. A pad counts
    by its bounding box on every layer, so an end just beside a turned pad may be missed, never invented."""
    found = []
    for i, s in enumerate(segments):
        for x, y in ((s[0], s[1]), (s[2], s[3])):
            r = s[4] / 2  # the round end of the track reaches this much further than its centre line
            if any(abs(x - p['x']) <= p['w'] / 2 + r and abs(y - p['y']) <= p['h'] / 2 + r for p in pads):
                continue
            if any(math.hypot(x - v[0], y - v[1]) <= max(r, VIA_REACH_NM) for v in vias):
                continue
            if any(j != i and t[5] == s[5] and point_segment_distance(x, y, t) <= (s[4] + t[4]) / 2
                   for j, t in enumerate(segments)):  # fmt: skip
                continue
            found.append((x, y, s[5]))
    return found


def audit_plane_paths(design: Design, copper: Mapping[str, Any], strip_inside: Callable[..., bool]) -> list[Report]:
    """plane_path rows: the vias that take each pad to a filled zone of its net on another layer, counting only those
    reached through copper as wide as the row asks. `copper` is kicad_worker.plane_copper: the nets' pads, tracks,
    vias and zones with the contacts KiCad reports. strip_inside is that of power_audit.py.

    Errs low, never high: every piece of the way lies within `within_nm` of the pad, a pour counts only where a
    straight strip of the asked width runs through it to the via, and nothing is followed through a via."""
    rows = []
    for item in json.loads(design['intent_json']).get('plane_paths', []):
        net = copper['nets'].get(item['net'], {})
        ref, _, number = item['pin'].rpartition('.')
        own = [p for p in net.get('pads', ()) if (p['ref'], p['pad']) == (ref, number)]
        surface = {layer for p in own if not p['drill'] for layer in p['layers']}
        planes = {z['id'] for z in net.get('zones', ()) if z['layer'] not in surface}
        ways, narrow = _ways_to_plane(item, net, own, surface, planes, strip_inside) if own and planes else ({}, [])
        by = Counter(ways.values())
        asked = f'through copper at least {item["min_width_nm"] / 1e6:g} mm wide'
        scope = f'{len(ways)} vias to the {item["net"]} plane within {item["within_nm"] / 1e6:g} mm of {item["pin"]} {asked}'
        scope += f' ({", ".join(f"{count} {how}" for how, count in sorted(by.items()))})' if ways else ''
        if not own or not planes:
            status = 'unverified'
            scope = (
                f'{item["pin"]} not found on the board'
                if not own
                else f'No filled zone of {item["net"]} on another layer'
            )
        else:
            status = 'pass' if len(ways) >= item['min_vias'] else 'fail'
            scope += f', {item["min_vias"]} needed' if status == 'fail' else ''
            scope += f'; not counted: track of {min(narrow) / 1e6:.2f} mm' if narrow and status == 'fail' else ''
        rows.append(
            dict(item, plane_vias=len(ways), ways=dict(by), narrow_nm=sorted(set(narrow)), status=status, scope=scope)
        )
    return rows


def _ways_to_plane(item, net, own, surface, planes, strip_inside):
    """({via or plated pad id: how the pad reaches it}, [widths of the tracks met that are too narrow])."""
    width, within = item['min_width_nm'], item['within_nm']
    near = lambda at: min(_box_distance(p['box'], at) for p in own) <= within
    touching = defaultdict(set)
    for a, b in net['contacts']:
        touching[a].add(b)
        touching[b].add(a)
    pads, tracks, vias = ({x['id']: x for x in net[kind]} for kind in ('pads', 'tracks', 'vias'))
    ways, narrow = {p['id']: 'plated pad' for p in own if p['drill'] and touching[p['id']] & planes}, []
    todo = [p['id'] for p in own]
    seen = set(todo)
    while todo:
        here = todo.pop()
        for key in touching[here] - seen:
            seen.add(key)
            if key in vias:
                if touching[key] & planes and near(vias[key]['at']):
                    ways[key] = 'in the pad' if here in pads and pads[here] in own else 'by track'
            elif key in tracks:
                t = tracks[key]
                if t['layer'] in surface and t['width'] < width:
                    narrow.append(t['width'])
                elif t['layer'] in surface and near(t['a']) and near(t['b']):
                    todo.append(key)
            elif key in pads and not pads[key]['drill'] and near(pads[key]['at']):
                todo.append(key)
    for zone in net['zones']:
        if zone['layer'] not in surface or (zone['spoke_nm'] is not None and zone['spoke_nm'] < width):
            continue
        for p in own:
            if zone['id'] not in touching[p['id']]:
                continue
            for key, via in vias.items():
                if key not in ways and zone['id'] in touching[key] and touching[key] & planes and near(via['at']) \
                        and _strip_to(p['box'], via['at'], width, zone, strip_inside):  # fmt: skip
                    ways[key] = 'by pour'
    return ways, narrow


def _strip_to(box, at, width, zone, strip_inside):
    """Whether a straight strip of the pour runs from the pad's edge, past its thermal gap, to the via at `at`."""
    x, y = min(max(at[0], box[0]), box[2]), min(max(at[1], box[1]), box[3])
    length, skip = math.hypot(at[0] - x, at[1] - y), zone['gap_nm'] + width / 2
    if length <= skip:
        return True
    start = (x + (at[0] - x) * skip / length, y + (at[1] - y) * skip / length)
    return strip_inside(zone['pieces'], start, at, width)


def audit_sense_taps(design: Design, copper: Mapping[str, Any]) -> list[Report]:
    """sense_tap rows: with the copper around the tap pad taken away, the sense pin must reach no other pad of its net.
    `copper` is kicad_worker.plane_copper. Copper that only touches counts as joined, so an error is on the strict side."""
    rows = []
    for item in json.loads(design['intent_json']).get('sense_taps', []):
        net = copper['nets'].get(item['net'], {})
        by_pin = defaultdict(list)
        for p in net.get('pads', ()):
            by_pin[f'{p["ref"]}.{p["pad"]}'].append(p)
        sense, tap = by_pin[item['pin']], by_pin[item['at']]
        missing = [pin for pin in (item['pin'], item['at']) if not by_pin[pin]]
        reached = lambda *cut: _pins_joined(net, sense, *cut)
        if missing:
            status, scope, met = 'unverified', f'{" and ".join(missing)} not found on the board', []
        elif item['at'] not in reached([], 0):
            status, scope, met = 'fail', f'{item["pin"]} is not joined to {item["at"]} by copper', []
        else:
            met = sorted(reached(tap, item['within_nm']) - {item['pin'], *item['also']})
            status = 'fail' if met else 'pass'
            scope = f'{item["pin"]} joins {item["net"]} within {item["within_nm"] / 1e6:g} mm of {item["at"]}'
            if met:
                scope = (f'{item["pin"]} joins {item["net"]} before {item["at"]}: without the copper within '
                         f'{item["within_nm"] / 1e6:g} mm of that pad it still reaches {", ".join(met[:6])}'
                         + (f' and {len(met) - 6} more' if len(met) > 6 else ''))  # fmt: skip
        rows.append(dict(item, reaches=met, status=status, scope=scope))
    return rows


def _pins_joined(net, start, cut, within):
    """{'REF.PAD'} of the pads that the copper of a net joins to the pads `start`, without the pads `cut` and what lies
    within `within` of them. A track is taken as pieces between the points where it leaves that area."""
    gone, near = {p['id'] for p in cut}, lambda at: any(_box_distance(p['box'], at) <= within for p in cut)
    tracks = [
        (t['layer'], a, b, t['width'], t['id']) for t in net['tracks'] for a, b in _outside_pieces(t['a'], t['b'], near)
    ]
    pads = [p for p in net['pads'] if p['id'] not in gone]
    vias = [v for v in net['vias'] if not near(v['at'])]
    joined = defaultdict(set)

    def join(a, b):
        joined[a].add(b)
        joined[b].add(a)

    solid = {x['id'] for x in (*pads, *vias)} | {z['id'] for z in net['zones']}
    for a, b in net['contacts']:  # pads, vias and zones as KiCad reports them; tracks by their pieces, below
        if a in solid and b in solid:
            join(a, b)
    for i, (layer, a, b, width, _) in enumerate(tracks):
        piece = (*a, *b, width, layer)
        for j, (other, c, d, wide, _) in enumerate(tracks[:i]):
            if other == layer and (_segment_gap(piece, (*c, *d, wide, other)) <= 0 or _cross(a, b, c, d)):
                join(i, j)
        for v in vias:
            if layer in v['layers'] and point_segment_distance(*v['at'], piece) <= (width + v['diameter']) / 2:
                join(i, v['id'])
        steps = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / 50000))
        points = [(a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps) for k in range(steps + 1)]
        for p in pads:
            if layer in p['layers'] and any(_box_distance(p['box'], at) <= width / 2 for at in points):
                join(i, p['id'])
        for z in net['zones']:
            if z['layer'] == layer and any(_in_pieces(z['pieces'], at) for at in points):
                join(i, z['id'])
    names = {p['id']: f'{p["ref"]}.{p["pad"]}' for p in pads}
    todo = [p['id'] for p in start]
    seen = set(todo)
    while todo:
        for key in joined[todo.pop()] - seen:
            seen.add(key)
            todo.append(key)
    return {names[key] for key in seen if key in names}


def _outside_pieces(a, b, near, step=20000):
    """The stretches of the segment ab whose points are not near, sampled every 0.02 mm."""
    count = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / step))
    points = [(a[0] + (b[0] - a[0]) * k / count, a[1] + (b[1] - a[1]) * k / count) for k in range(count + 1)]
    found, run = [], []
    for at in [*points, None]:
        if at is not None and not near(at):
            run.append(at)
        elif run:
            found.append((run[0], run[-1]))
            run = []
    return found


def _cross(a, b, c, d) -> bool:
    side = lambda p, q, r: (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def _in_polygon(points, at) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(points, [*points[1:], points[0]]):
        if (y1 > at[1]) != (y2 > at[1]) and at[0] < (x2 - x1) * (at[1] - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _in_pieces(pieces, at) -> bool:
    return any(
        _in_polygon(outline, at) and not any(_in_polygon(hole, at) for hole in holes) for outline, holes in pieces
    )


def _polygon_gap(points, a, b) -> float:
    """The distance from the segment ab to a polygon, 0 where it enters it."""
    if _in_polygon(points, a) or _in_polygon(points, b):
        return 0.0
    edges = list(zip(points, [*points[1:], points[0]]))
    if any(_cross(a, b, c, d) for c, d in edges):
        return 0.0
    return min(_segment_gap((*a, *b, 0), (*c, *d, 0)) for c, d in edges)


def audit_net_keepouts(
    design: Design, tracks: Tracks, vias: Mapping[str, Any], regions: Iterable[Mapping[str, Any]]
) -> list[Report]:
    """net_keepouts rows. regions (kicad_worker.net_regions): {id, points, layers, filled {net: mm2}, pads [REF.PAD]}, the
    outline on the saved board and what lies in it of zones and pads; vias: {net: [{at, diameter}]}, through all layers."""
    found = {r['id']: r for r in regions}
    rows = []
    for item in json.loads(design['intent_json']).get('net_keepouts', []):
        region = found.get(item['id'])
        if region is None or not region['points']:
            rows.append(dict(item, status='unverified', scope=f'{item["anchor"]} not found on the board'))
            continue
        said, inside = [], {}
        for net in item['nets']:
            mine = [s for s in tracks.get(net, ()) if s[5] in region['layers']
                    and _polygon_gap(region['points'], s[:2], s[2:4]) < s[4] / 2 - 1000]  # fmt: skip
            holes = [
                v
                for v in vias.get(net, ())
                if _polygon_gap(region['points'], v['at'], v['at']) < v['diameter'] / 2 - 1000
            ]
            area = region['filled'].get(net, 0)
            if mine or holes or area:
                inside[net] = dict(tracks=len(mine), vias=len(holes), filled_mm2=round(area, 3))
                parts = [f'{len(mine)} tracks'] * bool(mine) + [f'{len(holes)} vias'] * bool(holes)
                said.append(f'{net} with ' + ', '.join(parts + [f'{area:.2f} mm2 of zone'] * bool(area)))
        said += [f'the pad {pad}' for pad in region['pads']]
        where = f'the region around {item["anchor"]}' if item['anchor'] else 'the region'
        rows.append(dict(item, inside=inside, status='fail' if said else 'pass',
                         scope=f'In {where}: ' + ('; '.join(said) or f'no copper of {", ".join(item["nets"])}')))  # fmt: skip
    return rows


def open_vias_in_paste(
    design: Design, vias: Iterable[Mapping[str, Any]], apertures: Iterable[Mapping[str, Any]]
) -> list[Report]:
    """[{ref, at, drill_nm, treatment}]: the vias whose hole lies under a paste aperture, once each. apertures
    (kicad_worker.paste_apertures): {ref, points}. treatment: what Board.allow_via_in_pad states for the part."""
    treated = json.loads(design['intent_json']).get('via_treatment', {})
    boxes = [(a, *(f(p[k] for p in a['points']) for k in (0, 1) for f in (min, max))) for a in apertures if a['points']]
    found = []
    for via in vias:
        (x, y), r = via['at'], via['drill'] / 2
        for a, x1, x2, y1, y2 in boxes:
            if x1 - r < x < x2 + r and y1 - r < y < y2 + r and _polygon_gap(a['points'], via['at'], via['at']) < r:
                how = sorted(set(treated.get(a['ref'], {}).values()))
                found.append(
                    dict(ref=a['ref'], at=list(via['at']), drill_nm=via['drill'], treatment=how[0] if how else None)
                )
                break
    return found


def _box_distance(box, at) -> float:
    return math.hypot(max(box[0] - at[0], 0, at[0] - box[2]), max(box[1] - at[1], 0, at[1] - box[3]))


def _nearest(a: Sequence[Segment], b: Sequence[Segment]) -> float | None:
    """The least edge-to-edge distance (nm) between tracks of a and b on the same layer; None if none share one;
    negative where they overlap."""
    gaps = [_segment_gap(s, t) for s in a for t in b if s[5] == t[5]]
    return round(min(gaps)) if gaps else None


def _segment_gap(s: Segment, t: Segment) -> float:
    """Edge-to-edge distance between two straight tracks (they do not cross: a crossing would be a DRC short)."""
    centre = min(
        point_segment_distance(s[0], s[1], t),
        point_segment_distance(s[2], s[3], t),
        point_segment_distance(t[0], t[1], s),
        point_segment_distance(t[2], t[3], s),
    )
    return centre - (s[4] + t[4]) / 2


def audit_reference_continuity(
    design: Design,
    tracks: Tracks,
    covered: Covered,
    reference: Sequence[str | None],
    holes: Mapping[str, Sequence[tuple[float, float, float]]] | None = None,
) -> list[Report]:
    """covered(layer, x, y): True/False over filled adjacent reference zones, None when a declared
    zone is unfilled (export-time run); reference: per-layer reference net name or None.
    holes: {net: [(x, y, radius_nm)]}, the clearance holes a net's own vias and through-hole pads cut in
    the planes. A track point inside its own net's hole is not counted as uncovered: every layer change
    has it and no layout removes it. The length with those points counted stays in uncovered_raw_nm."""
    items = json.loads(design['intent_json']).get('reference_continuity', [])
    if not items:
        return []
    rows = []
    for item in items:
        limit = item.get('max_distance_nm')
        check = covered if limit is None else (lambda layer, x, y: covered(layer, x, y, limit))
        where = {n: [] for n in item['nets']}

        def own(net):
            spots = (holes or {}).get(net) or []
            if not spots:
                return check

            def inside(layer, x, y):
                state = check(layer, x, y)
                return (
                    True
                    if state is False and any((x - hx) ** 2 + (y - hy) ** 2 <= r * r for hx, hy, r in spots)
                    else state
                )

            return inside

        profile = {n: reference_profile(tracks.get(n, []), own(n), stretches=where[n]) for n in item['nets']}
        raw = {
            n: (reference_profile(tracks.get(n, []), check)[0] if (holes or {}).get(n) else profile[n][0])
            for n in item['nets']
        }
        per_net = {n: p[0] for n, p in profile.items()}
        status = (
            'unverified'
            if any(v is None for v in per_net.values())
            else 'pass'
            if max(per_net.values(), default=0) <= item['max_uncovered_nm']
            else 'fail'
        )
        rows.append(
            dict(
                item,
                uncovered_nm=per_net,
                longest_gap_nm={n: p[1] for n, p in profile.items()},
                layer_length_nm={n: {str(layer): size for layer, size in p[2].items()} for n, p in profile.items()},
                uncovered_raw_nm=raw,
                own_holes={n: len((holes or {}).get(n) or []) for n in item['nets']},
                uncovered_stretches={n: rows_[:20] for n, rows_ in where.items()},
                plane_distance_nm=getattr(covered, 'plane_distance_nm', None),
                reference_layers=reference,
                status=status,
                scope='Sampled track points over filled reference zones '
                + ('on adjacent layers' if limit is None else 'within the declared distance')
                + ("; a net's own via and through-hole pad clearance holes excluded" if holes else '')
                + '; not a return-path impedance model',
            )
        )
    return rows


def audit_impedances(
    design: Design, tracks: Tracks, planes_at: Callable[..., tuple], step_nm: float = 250000
) -> list[Report]:
    """impedance rows: the share of each net's saved track length whose width (and, where a pair runs coupled,
    its spacing to the partner) over the reference planes found under it gives an impedance in the window.

    planes_at(layer, x, y) -> (above, below, decided): the nearest layer on each side whose filled reference zone
    covers the point (None: none), decided False while zones are unfilled. Each track is sampled every step_nm;
    each sample stands for its share of the track. A stretch of a pair farther apart than 1.5 x the declared gap
    counts as two single lines (differential 2 Z0). Inside: the formula's whole range lies in the window;
    unverified: the range straddles an edge, the geometry is outside the formula's validity or no fill is known."""
    intent = json.loads(design['intent_json'])
    items = intent.get('impedances', [])
    if not items:
        return []
    if __package__:
        from pcbdc import transmission
    else:  # imported by bare name beside kicad_worker.py
        import transmission
    stack = intent.get('cross_section') or {}
    names = [l['name'] for l in design['layers']]
    pairs = {frozenset((d['a'], d['b'])): d['gap_nm'] for d in intent.get('diff_pairs', [])}
    rows = []
    for item in items:
        window = (item['ohms'] * (1 - item['tolerance_pct'] / 100), item['ohms'] * (1 + item['tolerance_pct'] / 100))
        gap = pairs.get(frozenset(item['nets'])) if len(item['nets']) == 2 else None
        tally = defaultdict(lambda: dict(total_nm=0.0, inside_nm=0.0, outside_nm=0.0, unverified_nm=0.0))
        worst, lacking = None, transmission.missing(stack) if stack else 'no stackup recorded'
        for net in item['nets']:
            partner = [s for n in item['nets'] if n != net for s in tracks.get(n, [])]
            for s in tracks.get(net, []):
                for at, share in _samples(s, step_nm):
                    piece = _impedance_sample(transmission, stack, s, at, partner, gap, planes_at, window)
                    counts = tally[names[s[5]]]
                    counts['total_nm'] += share
                    counts[piece['status'] + '_nm'] += share
                    if piece['status'] != 'inside' and (worst is None or piece['miss'] > worst['miss']):
                        worst = dict(piece, net=net, layer=names[s[5]], x_mm=round(at[0] / 1e6, 2),
                                     y_mm=round(at[1] / 1e6, 2))  # fmt: skip
        rows.append(_impedance_row(item, window, dict(tally), worst, lacking))
    return rows


def _samples(s, step_nm):
    """(point, length it stands for) along a segment."""
    size = segment_length(s)
    n = max(1, int(size / step_nm))
    return [((s[0] + (s[2] - s[0]) * (i + 0.5) / n, s[1] + (s[3] - s[1]) * (i + 0.5) / n), size / n) for i in range(n)]


def _impedance_sample(transmission, stack, s, at, partner, gap, planes_at, window):
    """{status: inside | outside | unverified, z0, range, width_mm, gap_mm, miss, reason} of one sample."""
    width = s[4] / 1e6
    out = dict(width_mm=round(width, 4), gap_mm=None)
    lacking = transmission.missing(stack) if stack else 'no stackup recorded'
    if lacking:
        return dict(out, status='unverified', miss=0.0, reason=lacking)
    above, below, decided = planes_at(s[5], at[0], at[1])
    if not decided:
        return dict(out, status='unverified', miss=0.0, reason='zones not filled')
    spacing = None
    if gap is not None:
        near = [point_segment_distance(at[0], at[1], t) - (s[4] + t[4]) / 2 for t in partner if t[5] == s[5]]
        spacing = min(near) if near and min(near) <= 1.5 * gap else None
    if gap is not None and spacing is not None:
        line = transmission.line_on(stack, s[5], above, below, width, max(spacing, 1.0) / 1e6)
        out['gap_mm'] = round(spacing / 1e6, 4)
    else:
        line = transmission.line_on(stack, s[5], above, below, width)
        if gap is not None and line.valid:  # apart from the partner: two single lines
            line = line._replace(z0=2 * line.z0, low=2 * line.low, high=2 * line.high, notes=('uncoupled',))
    if not line.valid:
        return dict(out, status='unverified', miss=math.inf if above is None and below is None else 0.0,
                    reason=line.reason)  # fmt: skip
    low, high = window
    status = 'inside' if low <= line.low and line.high <= high else (
        'outside' if line.high < low or line.low > high else 'unverified'
    )  # fmt: skip
    miss = max(low - line.z0, line.z0 - high, 0.0) if status == 'outside' else 0.0
    return dict(out, status=status, z0=round(line.z0, 2), range=[round(line.low, 2), round(line.high, 2)],
                miss=miss, model=line.model)  # fmt: skip


def _impedance_row(item, window, tally, worst, lacking):
    total = sum(t['total_nm'] for t in tally.values())
    inside = sum(t['inside_nm'] for t in tally.values())
    unsure = sum(t['unverified_nm'] for t in tally.values())
    fraction = inside / total if total else None
    if fraction is None:
        status = 'unverified'
    elif fraction >= item['min_fraction']:
        status = 'pass'
    else:
        status = 'fail' if (inside + unsure) / total < item['min_fraction'] else 'unverified'
    said = (
        f'{"/".join(item["nets"])}: {inside / 1e6:.2f} of {total / 1e6:.2f} mm in {window[0]:.1f}..{window[1]:.1f} '
        f'ohm ({fraction:.0%}, required {item["min_fraction"]:.0%}), {unsure / 1e6:.2f} mm undecided'
        if total
        else f'{"/".join(item["nets"])}: no saved tracks'
    )
    if worst:
        what = f'{worst["z0"]:.1f} ohm' if 'z0' in worst else worst.get('reason', '')
        said += (
            f'; worst {what} on {worst["layer"]} at ({worst["x_mm"]}, {worst["y_mm"]}) mm, width {worst["width_mm"]} mm'
            + (f', gap {worst["gap_mm"]} mm' if worst.get('gap_mm') else '')
        )
    if worst and worst.get('miss') == math.inf:
        worst['miss'] = None
    return dict(
        item,
        status=status,
        window_ohm=list(window),
        in_window_fraction=fraction,
        layers=tally,
        worst=worst,
        missing=lacking or None,
        impedance_said=said,
        scope='Saved track widths and pair spacing over the filled reference planes found under each sample, '
        'closed-form impedance (no field solver, no via or pad discontinuities)',
    )


def segment_length(s: Segment) -> float:
    """Length of one segment (x1, y1, x2, y2, ...)."""
    return math.hypot(s[2] - s[0], s[3] - s[1])


def point_segment_distance(px: float, py: float, s: Segment) -> float:
    """Distance from a point to the centerline of a segment."""
    ax, ay, bx, by = s[:4]
    dx, dy = bx - ax, by - ay
    size = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / size)) if size else 0.0
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def width_fraction(segments: Iterable[Segment], preferred_nm: float) -> tuple[float | None, float, float]:
    """(fraction of length at >= preferred width, total_nm, wide_nm)."""
    total = sum(segment_length(s) for s in segments)
    wide = sum(segment_length(s) for s in segments if s[4] >= preferred_nm)
    return (wide / total if total else None), total, wide


def current_width_share(segments: Iterable[Segment], required: Mapping[tuple[float, ...], float]) -> Report:
    """Length share of a net's segments meeting the width their own carried current needs.
    required: {(x1, y1, x2, y2, layer): required_width_nm} for segments on branch paths (power audit
    segment_currents, endpoints in either order). Segments not on any branch path (stitching,
    dangling, unrated parallel copper) are reported as off_path_nm, not counted as failing."""
    on = ok = off = 0.0
    worst = None
    for s in segments:
        need = required.get((*s[:4], s[5]))
        if need is None:
            need = required.get((s[2], s[3], s[0], s[1], s[5]))
        if need is None:
            off += segment_length(s)
            continue
        on += segment_length(s)
        if s[4] + 1 >= need:
            ok += segment_length(s)
        elif worst is None or need - s[4] > worst['deficit_nm']:
            worst = dict(
                width_nm=s[4],
                required_width_nm=need,
                deficit_nm=need - s[4],
                layer=s[5],
                x_mm=round((s[0] + s[2]) / 2e6, 2),
                y_mm=round((s[1] + s[3]) / 2e6, 2),
            )
    return dict(
        current_fraction=ok / on if on else None, on_path_nm=on, current_ok_nm=ok, off_path_nm=off, worst_short=worst
    )


def segment_index(
    segment_currents: Iterable[Mapping[str, Any]] | None,
) -> defaultdict[str, dict[tuple[float, ...], float]]:
    """{net: {(x1, y1, x2, y2, layer): required_width_nm}} from the power audit's segment_currents."""
    out = defaultdict(dict)
    for r in segment_currents or []:
        key = (r['x1'], r['y1'], r['x2'], r['y2'], r['layer'])
        out[r['net']][key] = max(out[r['net']].get(key, 0), r['required_width_nm'])
    return out


def pair_metrics(a: Sequence[Segment], b: Sequence[Segment], gap_nm: float) -> Report:
    """Lengths, skew and uncoupled length of two segment lists. A segment is coupled when its
    midpoint lies within 1.5 x gap + half the two widths of a partner segment on the same layer."""

    def coupled(mine, theirs):
        by_layer = defaultdict(list)
        for s in theirs:
            by_layer[s[5]].append(s)
        total = 0.0
        gaps = []
        for s in mine:
            mx, my = (s[0] + s[2]) / 2, (s[1] + s[3]) / 2
            best = min(
                (point_segment_distance(mx, my, t) - (s[4] + t[4]) / 2 for t in by_layer.get(s[5], [])), default=None
            )
            if best is not None and best <= 1.5 * gap_nm:
                total += segment_length(s)
                gaps.append(max(best, 0.0))
        return total, gaps

    la, lb = sum(map(segment_length, a)), sum(map(segment_length, b))
    ca, gaps_a = coupled(a, b)
    cb, gaps_b = coupled(b, a)
    gaps = gaps_a + gaps_b
    return dict(
        length_a_nm=la,
        length_b_nm=lb,
        skew_nm=abs(la - lb),
        uncoupled_a_nm=la - ca,
        uncoupled_b_nm=lb - cb,
        median_edge_gap_nm=statistics.median(gaps) if gaps else None,
    )


def uncovered_length(segments: Iterable[Segment], covered: Covered, step_nm: float = 100000) -> float | None:
    """Length of segments whose sample points are not covered; covered(layer, x, y) -> True/False,
    or None when coverage cannot be decided (no fill available), which makes the result None."""
    total = 0.0
    for s in segments:
        n = max(1, int(segment_length(s) / step_nm))
        miss = 0
        for i in range(n + 1):
            t = i / n
            state = covered(s[5], s[0] + (s[2] - s[0]) * t, s[1] + (s[3] - s[1]) * t)
            if state is None:
                return None
            miss += not state
        total += segment_length(s) * miss / (n + 1)
    return total


def reference_profile(
    segments: Iterable[Segment], covered: Covered, step_nm: float = 100000, stretches: list[Report] | None = None
) -> tuple[float | None, float | None, dict[int, float]]:
    """(uncovered length, longest continuous uncovered stretch, length per layer) of one net's segments.
    Stretches join across segments that meet at a point on the same layer. Uncovered values are None
    when coverage cannot be decided. A list passed as stretches receives one row per joined stretch,
    longest first: layer, length_nm and its bounding box (x1, y1, x2, y2) in nm."""
    by_layer = defaultdict(float)
    spans = []  # per piece: (layer, x1, y1, x2, y2)
    pieces, at = [], defaultdict(list)  # uncovered pieces [length]; (layer, x, y) -> piece indices ending there
    total = 0.0
    for s in segments:
        size = segment_length(s)
        by_layer[s[5]] += size
        n = max(1, int(size / step_nm))
        states = []
        for i in range(n + 1):
            t = i / n
            state = covered(s[5], s[0] + (s[2] - s[0]) * t, s[1] + (s[3] - s[1]) * t)
            if state is None:
                return None, None, dict(by_layer)
            states.append(bool(state))
        total += size * states.count(False) / (n + 1)
        i = 0
        while i <= n:
            if states[i]:
                i += 1
                continue
            j = i
            while j < n and not states[j + 1]:
                j += 1
            pieces.append(size * (j - i + 1) / (n + 1))
            spans.append((s[5],) + tuple(s[k] + (s[k + 2] - s[k]) * u / n for u in (i, j) for k in (0, 1)))
            if i == 0:
                at[(s[5], s[0], s[1])].append(len(pieces) - 1)
            if j == n:
                at[(s[5], s[2], s[3])].append(len(pieces) - 1)
            i = j + 1
    parent = list(range(len(pieces)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for members in at.values():
        for other in members[1:]:
            parent[find(other)] = find(members[0])
    joined = defaultdict(float)
    for i, size in enumerate(pieces):
        joined[find(i)] += size
    if stretches is not None:
        boxes = {}
        for i, (layer, x1, y1, x2, y2) in enumerate(spans):
            b = boxes.setdefault(find(i), [layer, min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)])
            b[1:] = [min(b[1], x1, x2), min(b[2], y1, y2), max(b[3], x1, x2), max(b[4], y1, y2)]
        stretches.extend(
            sorted(
                (dict(layer=b[0], length_nm=joined[k], box_nm=b[1:]) for k, b in boxes.items()),
                key=lambda r: -r['length_nm'],
            )
        )
    return total, max(joined.values(), default=0.0), dict(by_layer)


# ---- Part 3: access ledger (advisory) ----
#
# An accounting of what is known about reaching every pad of a checked board: which obligation the pad has
# (none, a net with other pads, a plane, a declared power path), what the check and the native access census
# observed, and which evidence is still missing. It is deliberately not a routing-feasibility score: it
# never claims that a pad can or cannot be reached. `audit_ledger` verifies that nothing was left out.
# next_gate names the verification step that would settle an item, acceptance_id the step and the object:
# package-ownership (joint package plans and external contacts), package-escapes (escapes and boundary
# access), plane-attachment (each terminal bound to its checked plane), power-copper (power sizing),
# global-routing (channels and the global plan) and routing-complete; several steps are joined with '/'.

ACCESS_CATEGORIES = {
    'checker/model-limitation': 'package-ownership',
    'sampling/work-limit': 'package-escapes',
    'sampled-static-geometry/rule-conflict': 'package-escapes',
    'fixed/protected-copper': 'package-ownership',
    'absent-verified-plane-attachment': 'plane-attachment',
    'checked-electrical-open': 'package-escapes',
    'channel/global-limitation': 'global-routing',
}


def build_ledger(
    design: Design,
    poses: Sequence[Mapping[str, Any]],
    points: Sequence[Mapping[str, Any]],
    copper: Sequence[Mapping[str, Any]],
    review: Mapping[str, Any],
    diagnostic: Mapping[str, Any],
    guides: Mapping[str, Any] | None = None,
) -> Report:
    """The ledger of one checked board.

    poses and points: native poses per component and pad centers per pad. copper: native copper items as
    dicts. review: the reviewed row with its 'check' and 'native' reports. diagnostic: the native access
    census (one probe per pad). guides: global guides, for the planner tasks that touched each pad."""
    facts = _ledger_facts(design, poses, points, copper, review, diagnostic, guides)
    board, check, plane_nets, power = facts.board, facts.check, facts.plane_nets, facts.power
    terminals = []
    packages = []
    for ci, c in enumerate(design['components']):
        metadata = json.loads(c['metadata_json'])
        numbers = {str(p['number']) for p in metadata['pins'].values()}
        package_id = board + '/package/' + c['reference']
        members = []
        for i in range(c['first_pad'], c['first_pad'] + c['pad_count']):
            terminal = _ledger_terminal(facts, ci, c, i, metadata, numbers, package_id)
            members.append(terminal['id'])
            terminals.append(terminal)
        packages.append(
            dict(
                id=package_id,
                component=ci,
                reference=c['reference'],
                footprint=c['footprint'],
                module=c['module'],
                pose=poses[ci],
                terminals=members,
                acceptance_id='package-escapes/' + package_id,
                source=metadata['source'],
            )
        )
    requirements = _ledger_requirements(design, check, board, power)
    compatibility = json.loads(design['compatibility_json'])
    compatibility_actions = _compatibility_actions(board, compatibility)
    return dict(
        version=1,
        board=board,
        physical_digest=review['physical_digest'],
        board_sha256=check['board_sha256'],
        counts=_ledger_counts(terminals, packages, plane_nets),
        terminals=terminals,
        packages=packages,
        requirements=requirements,
        power=power,
        checked_connectivity=check['connectivity']['groups'],
        native_connectivity=review['native']['connectivity']['groups'],
        planes=design['planes'],
        rules=design['rules'],
        net_rules=design['nets'],
        permissions=json.loads(design['intent_json']).get('permissions'),
        compatibility=compatibility,
        compatibility_actions=compatibility_actions,
        physical_intent=json.loads(design['physical_json']),
        load_tolerances=json.loads(design['intent_json']).get('load_tolerances', []),
        role_annotation_scope=(
            'Logical pin role declarations are preserved; passive roles do not establish power or signal function. '
            'Only frozen power trees and plane declarations classify those access obligations.'
        ),
        checked_opens=check['missing_connection_records'],
        check_scope='Original scored checked board; access census does not change copper or certify joint feasibility',
    )


def _ledger_facts(design, poses, points, copper, review, diagnostic, guides):
    """Check that the inputs describe one board state and index them for the per-pad rows: pads and checked
    groups per net, plane nets, declared power pins, and what the planner and the native router recorded
    per pad."""
    from pcbdc.check import partition_index

    board = design['name']
    check = review['check']
    expected = {i: p['net'] for i, p in enumerate(design['pads']) if p['net'] >= 0}
    checked_index = partition_index(check['connectivity'], expected)
    native_index = partition_index(review['native']['connectivity'], expected)
    if not diagnostic['complete'] or [p['pad'] for p in diagnostic['pads']] != list(range(len(design['pads']))):
        raise ValueError('Incomplete native access census')
    if diagnostic['physical_digest'] != review['physical_digest']:
        raise ValueError('Access census geometry mismatch')
    net_pads = defaultdict(list)
    checked_groups = defaultdict(list)
    for i, p in enumerate(design['pads']):
        if p['net'] >= 0:
            net_pads[p['net']].append(i)
    for g in check['connectivity']['groups']:
        checked_groups[g['net']].append(g)
    plane_nets = {p['net'] for p in design['planes']}
    power = power_diagnosis(design, check, board)
    power_pins = set()
    for model in power['models']:
        for tree in model['model']['trees'].values():
            power_pins.update((n['pin']['ref'], str(n['pin']['pin'])) for n in tree['nodes'])
    historical = defaultdict(list)
    for t in (guides or {}).get('coordination', {}).get('tasks', []):
        for b in t['branches']:
            for p in (b['a'], b['b']):
                if p < len(design['pads']):
                    historical[p].append(
                        dict(id=t['id'], name=t['name'], admitted=t['admitted'], selected=t['selected'])
                    )
    failures = defaultdict(list)
    for f in review['native'].get('detailed', {}).get('failures', []):
        failures[f['pad']].append(f)
    raw_proposals = {p['pad']: p for p in review['native'].get('detailed', {}).get('access_proposals', [])}
    return SimpleNamespace(
        design=design,
        board=board,
        check=check,
        review=review,
        diagnostic=diagnostic,
        copper=copper,
        poses=poses,
        points=points,
        checked_index=checked_index,
        native_index=native_index,
        net_pads=net_pads,
        checked_groups=checked_groups,
        plane_nets=plane_nets,
        power_pins=power_pins,
        historical=historical,
        failures=failures,
        raw_proposals=raw_proposals,
        power=power,
    )


def _ledger_counts(terminals, packages, plane_nets):
    """The totals of a ledger. The two 'certified' counts are zero: nothing here certifies access."""
    return dict(
        physical_pads=len(terminals),
        components=len(packages),
        required_terminals=sum(t['required'] for t in terminals),
        obligations=dict(Counter(t['obligation'] for t in terminals)),
        required_plane_terminals=sum(t['required'] and t['net'] in plane_nets for t in terminals),
        native_tree_members=sum(t['required'] and len(t['native_group_pads']) > 1 for t in terminals),
        required_terminals_on_split_nets=sum(t['required'] and not t['net_checked_connected'] for t in terminals),
        required_with_current_nontrivial_sample=sum(
            t['required'] and any(l['nontrivial_samples'] for l in t['current_samples']) for t in terminals
        ),
        required_without_current_nontrivial_sample=sum(
            t['required'] and not any(l['nontrivial_samples'] for l in t['current_samples']) for t in terminals
        ),
        certified_joint_plan_terminals=0,
        certified_usable_boundary_terminals=0,
        issue_categories=dict(Counter(o['category'] for t in terminals for o in t['observations'])),
    )


def _ledger_terminal(facts, ci, c, i, metadata, numbers, package_id):
    """The ledger row of pad i of component c."""
    design, board, check, review = facts.design, facts.board, facts.check, facts.review
    net_pads, plane_nets = facts.net_pads, facts.plane_nets
    p = design['pads'][i]
    n = p['net']
    probe = facts.diagnostic['pads'][i]
    terminal_id = board + '/' + p['identity']
    bound = n >= 0
    required = bound and len(net_pads[n]) > 1
    if p['kind'] == 'NonPlated' or not p['copper_layers']:
        obligation = 'mechanical/no-copper'
    elif not bound:
        obligation = 'explicit-no-connect' if p['number'] in numbers else 'unbound-physical-obstacle'
    elif not required:
        obligation = 'single-physical-terminal/no-interterminal-route'
    elif n in plane_nets:
        obligation = 'reference-plane-access'
    elif (c['reference'], p['number']) in facts.power_pins:
        obligation = 'declared-power-path-access'
    else:
        obligation = 'multi-terminal-net-access'
    # Duplicate physical pads of one logical pin remain separate obligations.
    if required and obligation in ('mechanical/no-copper', 'explicit-no-connect', 'unbound-physical-obstacle'):
        raise ValueError('Required terminal lacks copper')
    groups = facts.checked_groups[n] if bound else []
    native_group = review['native']['connectivity']['groups'][facts.native_index[i][1]] if bound else None
    checked_group = check['connectivity']['groups'][facts.checked_index[i][1]] if bound else None
    observations = _terminal_observations(facts, i, n, probe, groups, package_id) if required else []
    return dict(
        id=terminal_id,
        pad=i,
        component=ci,
        package_id=package_id,
        footprint=c['footprint'],
        number=p['number'],
        logical_pin_declared=p['number'] in numbers,
        banks=[
            package_id + '/row-y/' + str(p['local']['y']),
            package_id + '/column-x/' + str(p['local']['x']),
        ],
        bank_basis='Exact local-coordinate rows and columns; descriptive, not inferred routing order',
        obligation=obligation,
        required=required,
        net=n,
        net_identity=design['nets'][n]['name'] if bound else None,
        pose=facts.poses[ci],
        world=facts.points[i],
        source=metadata['source'],
        pad_definition=p,
        net_rules=design['nets'][n] if bound else None,
        physical_terminal_count=len(net_pads[n]) if bound else 0,
        checked_group=group_id(board, checked_group) if bound else None,
        checked_group_pads=checked_group['pads'] if bound else [],
        native_group=group_id(board, native_group) if bound else None,
        native_group_pads=native_group['pads'] if bound else [],
        net_checked_connected=len(groups) == 1 if bound else None,
        direct_plane_layer_available=any(
            z['net'] == n and p['copper_layers'] & (1 << z['layer']) for z in design['planes']
        ),
        plane_attachment_verified=False if n in plane_nets else None,
        joint_plan=dict(status='not-represented', next_gate='package-ownership')
        if required
        else dict(status='not-required'),
        usable_boundary=dict(status='not-verified-by-current-model', next_gate='package-escapes')
        if required
        else dict(status='not-required'),
        current_samples=probe['layers'],
        exact_sample_blockers=_sample_blockers(facts, probe),
        diagnostic_scope=facts.diagnostic['scope'],
        historical_global_tasks=facts.historical[i],
        historical_access_proposal=facts.raw_proposals.get(i),
        historical_access_scope='Prior/scratch context; not a current selected-plan or boundary certificate',
        observations=observations,
    )


def _terminal_observations(facts, i, n, probe, groups, package_id):
    """What is still unproven about a required pad: each with a category, the evidence and the next action."""
    board = facts.board
    observations = []
    observations.append(
        dict(
            category='checker/model-limitation',
            acceptance_id='package-ownership/plan',
            evidence='No persisted package-owned joint-plan/boundary contract in the current snapshot',
            next_action='Represent and validate joint package ownership and external contacts',
        )
    )
    observations.append(
        dict(
            category='checker/model-limitation',
            acceptance_id='package-escapes/' + package_id,
            evidence='Radial samples are not a joint plan or usable-channel boundary certificate',
            next_action='Realize compatible escapes and exact boundary-access witnesses',
        )
    )
    if n in facts.plane_nets:
        observations.append(
            dict(
                category='absent-verified-plane-attachment',
                acceptance_id='plane-attachment/' + board,
                evidence=(
                    'Checked net partition is known; individual terminal-to-filled-zone/thermal witness is not recorded'
                ),
                next_action='Bind each required terminal to its intended checked plane attachment',
            )
        )
    if len(groups) > 1:
        count = sum(l['nontrivial_samples'] for l in probe['layers'])
        kinds = {h['kind'] for h in probe['sample_first_blockers']}
        category = (
            'fixed/protected-copper'
            if not count and 'copper' in kinds
            else 'sampled-static-geometry/rule-conflict'
            if not count and kinds
            else 'sampling/work-limit'
        )
        observations.append(
            dict(
                category=category,
                acceptance_id='package-escapes/' + package_id,
                evidence=dict(
                    checked_net_partitions=len(groups),
                    sampled_nontrivial_escapes=count,
                    native_failure_records=facts.failures[i],
                ),
                next_action=(
                    'Inspect exact sample blockers, replace only proven generated accesses jointly, then '
                    'establish boundary access; no infeasibility claim'
                ),
            )
        )
    return observations


def _sample_blockers(facts, probe):
    """The first object each access sample of a pad ran into, with the id of that object."""
    design, board, copper = facts.design, facts.board, facts.copper
    blockers = []
    for h in probe['sample_first_blockers']:
        hit = dict(h)
        kind, index = h['kind'], h['object']
        if kind == 'copper':
            if not 0 <= index < len(copper):
                raise ValueError('Bad copper blocker index')
            hit.update(
                object_id=board + '/copper/' + str(index),
                geometry=copper[index],
                ownership='unproven/protected until package ownership establishes replacement authority',
            )
        elif kind in ('pad', 'pad-hole'):
            hit.update(object_id=board + '/' + design['pads'][index]['identity'])
        else:
            hit.update(object_id=board + '/' + kind + ('/' + str(index) if index != 2**32 - 1 else ''))
        blockers.append(hit)
    return blockers


def _ledger_requirements(design, check, board, power):
    """Every requirement the board must keep, each assigned to the stage that verifies it: the declared
    requirements with their checked status, then fabrication rules, planes, exclusions, allowed overlaps,
    net rules, placement domains and the declared power inputs."""
    requirements = []
    for q in check['requirements']:
        item = dict(q, id=board + '/requirement/' + q['id'], declaration_id=q['id'])
        item['next_gate'] = (
            'routing-complete'
            if q['id'] == 'routing-complete'
            else 'power-copper'
            if q.get('check') == 'power-audit'
            else 'global-routing'
            if q['id'] == 'single-sided-smt'
            else 'unassigned'
        )
        item['next_action'] = 'Preserve original class and threshold; verify at the assigned step'
        requirements.append(item)
    for field, value in sorted(design['rules'].items()):
        requirements.append(
            dict(
                id=board + '/fabrication/' + field,
                cls='hard',
                value=value,
                next_gate='package-escapes/plane-attachment/power-copper/global-routing',
                next_action='Keep original rule and check exact exported geometry',
                evidence='Frozen design rules and independently checked project binding',
            )
        )
    for i, p in enumerate(design['planes']):
        requirements.append(
            dict(
                id=board + '/plane/' + str(i),
                cls='hard',
                value=p,
                next_gate='plane-attachment',
                next_action='Preserve geometry/rules and establish per-terminal checked fill/thermal attachment',
            )
        )
    for i, p in enumerate(design['exclusions']):
        requirements.append(
            dict(
                id=board + '/exclusion/' + str(i),
                cls='hard',
                value=p,
                next_gate='package-escapes/global-routing',
                next_action='Respect original anchored/layer exclusion semantics',
            )
        )
    for i, p in enumerate(design['allowed_overlaps']):
        requirements.append(
            dict(
                id=board + '/declared-overlap/' + str(i),
                cls='authorized-exception',
                value=p,
                next_gate='global-routing',
                next_action='Allow only this exact declared mechanical exception',
            )
        )
    for i, n in enumerate(design['nets']):
        requirements.append(
            dict(
                id=board + '/net-rule/' + str(i),
                cls='mixed',
                value=n,
                hard_fields=['width_nm', 'clearance_nm', 'allowed_layers'],
                preference_fields=['preferred_width_nm', 'priority'],
                next_gate='package-escapes/power-copper/global-routing',
                next_action='Preserve hard net rules; verify power sizing separately from preferences',
            )
        )
    for c in design['components']:
        requirements.append(
            dict(
                id=board + '/placement/' + c['reference'],
                cls='hard',
                value=dict(domain=c['domain'], overhang_nm=c['overhang_nm']),
                next_gate='package-ownership/global-routing',
                next_action='Respect original position/orientation/side permissions and exact overhang/placement rules',
            )
        )
    for i, p in enumerate(power.get('pin_requirements', [])):
        requirements.append(
            dict(
                id=board + '/power-pin/' + str(i),
                cls='declared-planning-input',
                value=p,
                next_gate='power-copper',
                next_action=(
                    'Preserve mode/current/contact assumptions; qualify geometry and report unverified ratings '
                    'separately'
                ),
            )
        )
    for i, p in enumerate(power.get('notes', [])):
        requirements.append(
            dict(
                id=board + '/power-scope/' + str(i),
                cls='declared-scope-and-assumptions',
                value=p,
                next_gate='power-copper',
                next_action=(
                    'Check positive-supply copper only under the declared scope; preserve excluded '
                    'device/return/thermal qualifications'
                ),
            )
        )
    return requirements


def _compatibility_actions(board, compatibility):
    """One follow-up per entry of the design's compatibility notes."""
    compatibility_actions = []
    for collection in ('issues', 'preserved_unverified', 'legacy_tuning'):
        values = compatibility.get(collection, [])
        if isinstance(values, dict):
            values = [dict(path=k, value=v) for k, v in values.items()]
        for i, value in enumerate(values):
            compatibility_actions.append(
                dict(
                    id=board + '/compatibility/' + collection + '/' + str(i),
                    original=value,
                    classification='checker/model-limitation',
                    next_gate='package-ownership/package-escapes/plane-attachment/power-copper/global-routing'
                    if collection != 'legacy_tuning'
                    else 'not-checked/tuning-setting',
                    next_action=(
                        'Compare preserved declaration with current normalized IR and independent checker; historical '
                        'compatibility text is not a current checker result'
                    ),
                )
            )
    return compatibility_actions


def audit_ledger(design: Design, ledger: Mapping[str, Any]) -> Report:
    """Independent coverage contract: accounting completeness, not access success."""
    terminals = ledger['terminals']
    board = design['name']
    if [t['pad'] for t in terminals] != list(range(len(design['pads']))):
        raise ValueError('Missing/duplicated physical pad coverage')
    if len({t['id'] for t in terminals}) != len(terminals):
        raise ValueError('Repeated terminal identity')
    counts = Counter(p['net'] for p in design['pads'] if p['net'] >= 0)
    for p, t in zip(design['pads'], terminals):
        if t['id'] != board + '/' + p['identity'] or t['pad_definition'] != p or t['net'] != p['net']:
            raise ValueError('Changed terminal identity/definition')
        required = p['net'] >= 0 and counts[p['net']] > 1
        if t['required'] != required:
            raise ValueError('Dropped required access obligation')
        if required and (
            not t['observations']
            or any(
                o['category'] not in ACCESS_CATEGORIES or not o.get('next_action') or not o.get('acceptance_id')
                for o in t['observations']
            )
        ):
            raise ValueError('Unclassified required access obligation')
        if t['joint_plan']['status'] != 'not-required' and t['joint_plan']['status'] != 'not-represented':
            raise ValueError('Unproven joint plan claim')
        if any(l['usable_boundary_verified'] for l in t['current_samples']):
            raise ValueError('Unproven boundary claim')
        if any(o['category'] == 'channel/global-limitation' for o in t['observations']):
            raise ValueError('Downstream cause lacks a joint boundary witness')
    if {p['component'] for p in ledger['packages']} != set(range(len(design['components']))):
        raise ValueError('Incomplete package coverage')
    if ledger['counts']['physical_pads'] != len(terminals) or ledger['counts']['required_terminals'] != sum(
        t['required'] for t in terminals
    ):
        raise ValueError('False coverage denominator')
    if sum(ledger['counts']['obligations'].values()) != len(terminals):
        raise ValueError('Unaccounted obligation category')
    for q in ledger['requirements']:
        if not q.get('next_gate') or not q.get('next_action'):
            raise ValueError('Unassigned requirement')
    expected = {board + '/requirement/' + q['id'] for q in json.loads(design['intent_json'])['requirements']}
    actual = {q['id'] for q in ledger['requirements'] if 'declaration_id' in q}
    if actual != expected:
        raise ValueError('Missing declared requirement')
    if {q['id'] for q in ledger['requirements'] if '/fabrication/' in q['id']} != {
        board + '/fabrication/' + k for k in design['rules']
    }:
        raise ValueError('Missing fabrication rule')
    return dict(
        physical_pads=len(terminals),
        required_terminals=sum(t['required'] for t in terminals),
        unclassified=0,
        access_feasibility_certified=False,
    )


def power_diagnosis(design: Design, check: Mapping[str, Any], board: str) -> Report:
    """Deduplicate declared branches and compare their endpoints with KiCad."""
    from pcbdc.check import partition_index

    intent = json.loads(design['intent_json'])
    declared = []
    notes = []
    pin_requirements = []
    for item in intent.get('frozen_inputs', []):
        routing = item.get('value', {}).get('routing', {})
        if 'power_tree' in routing:
            declared.append(dict(sha256=item['sha256'], model=routing['power_tree']))
            notes.append(routing.get('power_notes', {}))
            pin_requirements.extend(routing.get('power_pin_requirements', []))
    if not declared:
        return dict(
            required=False,
            models=[],
            branches=[],
            scenarios=[],
            notes=[],
            requirements=check.get('connectivity', {}).get('power', {}).get('requirements', []),
        )
    if len(declared) != 1:
        raise ValueError('Ambiguous frozen power forest')
    pins = defaultdict(list)
    for i, p in enumerate(design['pads']):
        pins[(design['components'][p['component']]['reference'], p['number'])].append(i)
    index = partition_index(check['connectivity'])
    measured = {(c['tree'], c['mode']): c for c in check['connectivity']['power']['cases']}
    rows = {}
    scenarios = []
    for tree_name, tree in sorted(declared[0]['model']['trees'].items()):
        nodes = {n['id']: n for n in tree['nodes']}
        for mode in tree['modes']:
            key = (tree_name, mode)
            if key not in measured:
                raise ValueError('Missing checked power scenario')
            case = measured[key]
            samples = {p['branch']: p for p in case['branches']}
            scenarios.append(
                dict(
                    id=board + '/power/' + tree_name + '/' + mode,
                    tree=tree_name,
                    mode=mode,
                    declared_nodes=tree['nodes'],
                    source_capacity=case['source_capacity'],
                    targets=case['targets'],
                    environment=tree['environment'],
                )
            )
            for branch in tree['branches']:
                _diagnose_branch(rows, board, branch, nodes, pins, index, samples, scenarios[-1]['id'])
    expected = {(t, m) for t, tree in declared[0]['model']['trees'].items() for m in tree['modes']}
    if set(measured) != expected:
        raise ValueError('Unexpected or missing power scenarios')
    branches = sorted(rows.values(), key=lambda r: r['id'])
    missing = [
        r
        for r in branches
        if any(o['evidence'] and o['evidence']['status'] == 'no-explicit-path' for o in r['occurrences'])
    ]
    return dict(
        required=True,
        models=declared,
        branches=branches,
        scenarios=scenarios,
        notes=notes,
        pin_requirements=pin_requirements,
        missing_declared_branches=len(missing),
        missing_occurrences=sum(
            o['evidence'] is not None and o['evidence']['status'] == 'no-explicit-path'
            for r in branches
            for o in r['occurrences']
        ),
        missing_branch_categories=dict(
            Counter(
                'checker/model-limitation' if r['checked_same_component'] else 'checked-electrical-open'
                for r in missing
            )
        ),
        requirements=check['connectivity']['power']['requirements'],
        contact_models=check['connectivity']['power'].get('contact_models', []),
    )


def _diagnose_branch(rows, board, branch, nodes, pins, index, samples, scenario_id):
    """Add one occurrence of a declared branch (in one tree and mode) to its row: whether KiCad joins its
    two ends, the audit's evidence for it and what to do next."""
    from pcbdc.project import digest

    kind = branch.get('kind', 'wire')
    identity = (branch['from'], branch['to'], kind)
    row = rows.setdefault(
        identity,
        dict(
            id=board + '/power-branch/' + digest(identity)[:16],
            from_node=branch['from'],
            to_node=branch['to'],
            kind=kind,
            from_pin=nodes[branch['from']]['pin'],
            to_pin=nodes[branch['to']]['pin'],
            occurrences=[],
        ),
    )
    ends = []
    for node in (branch['from'], branch['to']):
        pin = nodes[node]['pin']
        pads = pins[(pin['ref'], str(pin['pin']))]
        if not pads:
            raise ValueError('Power pin absent from physical input')
        ends.append(sorted(pads))
    joined = bool({index[p] for p in ends[0]} & {index[p] for p in ends[1]})
    evidence = samples.get(branch['id'])
    if kind == 'converter':
        category = 'checker/model-limitation'
        action = 'Preserve declared conversion/current model; device losses excluded by frozen copper-drop scope'
    elif evidence is None:
        raise ValueError('Missing wire branch evidence')
    elif evidence['status'] == 'no-explicit-path':
        category = 'checker/model-limitation' if joined else 'checked-electrical-open'
        action = (
            'Inspect excluded direct/edge/plane contacts and branch layer restrictions; do not assume an ideal short'
            if joined
            else 'Coordinate endpoint access and realize the missing declared power path'
        )
    else:
        category = None
        action = 'Retain path witness and verify cumulative per-target bound and declared capacities'
    row.update(from_pads=ends[0], to_pads=ends[1], checked_same_component=joined)
    row['occurrences'].append(
        dict(
            scenario_id=scenario_id,
            declaration=branch,
            evidence=evidence,
            category=category,
            next_action=action,
        )
    )


def group_id(board: str, group: Mapping[str, Any]) -> str:
    """A stable id for one connectivity group of a board."""
    from pcbdc.project import digest

    return board + '/group/' + digest(dict(net=group['net'], pads=sorted(group['pads'])))[:16]


def open_records(
    design: Design, pcb_text: str, drc: Mapping[str, Any], terminals: Sequence[Mapping[str, Any]]
) -> list[Report]:
    """Bind every raw KiCad open to exact object UUIDs and net identities."""
    from pcbdc.compiler import child, children, parse

    tree = parse(pcb_text)
    board = design['name']
    nets = {n['name']: i for i, n in enumerate(design['nets'])}
    objects = {}
    for t in terminals:
        key = kicad_id(board, design['pads'][t['pad']]['identity'])
        objects[key] = dict(kind='pad', terminal=t['id'], net=t['net'])
    for kind in ('segment', 'via', 'arc', 'zone'):
        for obj in children(tree, kind):
            key = child(obj, 'uuid')
            net = child(obj, 'net')
            if key and net:
                if net[0] not in nets:
                    raise ValueError('Unknown exact PCB net identity')
                objects[key[0]] = dict(kind=kind, net=nets[net[0]])
    rows = []
    for i, record in enumerate(drc['unconnected_items']):
        endpoints = [dict(item, **objects[item['uuid']]) for item in record['items']]
        ids = {item['net'] for item in endpoints}
        if len(ids) != 1:
            raise ValueError('KiCad open crosses net identity')
        net = ids.pop()
        members = [t for t in terminals if t['net'] == net]
        if len({t['checked_group'] for t in members}) < 2:
            raise ValueError('Open record disagrees with checked partitions')
        categories = sorted({o['category'] for t in members for o in t['observations']})
        if not categories:
            raise ValueError('Unclassified checked open')
        rows.append(
            dict(
                id=board + '/checked-open/' + str(i),
                net=net,
                net_identity=design['nets'][net]['name'],
                endpoints=endpoints,
                categories=categories,
                terminal_obligations=[t['id'] for t in members],
                next_action='Establish joint package/boundary witnesses before assigning a downstream cause',
                raw_record=record,
            )
        )
    return rows


# ---- Part 4: pin-swap advisory ----
#
# Checked opens on pins that are logically swappable while the design forbids pin swaps
# (`d.permit(pin_swaps=False)`). Heuristic and advisory only; it never changes the design or routing.
# Equivalent pin groups come from a small table of logic families (SWAP_FAMILIES). Identical parts in one
# design are reported together because a chain position or bit map can also move between them. The firmware
# or bit mapping must follow any swap.


def advise(design: Design, drc: Mapping[str, Any]) -> Report | None:
    """Return an advisory dict, or None when swaps are permitted or no open touches a group."""
    intent = json.loads(design.get('intent_json') or '{}')
    if intent.get('permissions', {}).get('pin_swaps', True):
        return None
    opens = open_nets(drc)
    if not opens:
        return None
    net_names = [n['name'] for n in design['nets']]
    pads = design['pads']
    parts = []
    for component in design['components']:
        family = next(
            (
                (label, groups)
                for pattern, label, groups in SWAP_FAMILIES
                if re.search(pattern, component.get('value') or '', re.I)
            ),
            None,
        )
        if not family:
            continue
        label, groups = family
        own = pads[component['first_pad'] : component['first_pad'] + component['pad_count']]
        by_number = {p['number']: (net_names[p['net']] if p['net'] >= 0 else None) for p in own}
        for name, pins in groups.items():
            # Unconnected or ground-tied group pins are spare bit slots.
            nets = {pin: (None if (by_number.get(pin) or '').endswith('GND') else by_number.get(pin)) for pin in pins}
            touched = sorted({n for n in nets.values() if n and n in opens})
            if touched:
                parts.append(
                    dict(
                        reference=component['reference'],
                        value=component['value'],
                        group=name,
                        meaning=label,
                        open_nets=touched,
                        open_records=sum(opens.count(n) for n in touched),
                        spare_pins=sorted(p for p, n in nets.items() if n is None),
                    )
                )
    if not parts:
        return None
    total = sum(p['open_records'] for p in parts)
    return dict(
        kind='pin-swap-advisory',
        permitted=False,
        open_records=total,
        of_open_records=len(opens),
        parts=parts,
        message=f'{total}/{len(opens)} checked opens touch logically swappable pins on '
        f'{", ".join(sorted({p["reference"] for p in parts}))}; pin swaps are disallowed '
        '(d.permit(pin_swaps=False)). Allowing swaps may remove crossings; firmware maps must follow.',
    )


def advise_files(design_path: Path | str, drc_path: Path | str) -> Report | None:
    """`advise` for a design.json and a KiCad DRC report on disk."""
    return advise(json.loads(Path(design_path).read_text()), json.loads(Path(drc_path).read_text()))


def open_nets(drc: Mapping[str, Any]) -> list[str]:
    """Net name per KiCad unconnected record."""
    nets = []
    for item in drc.get('unconnected_items', []):
        found = NET_IN_BRACKETS.search(item['items'][0]['description'])
        if found:
            nets.append(found.group(1))
    return nets


# Value/MPN pattern -> named groups of mutually swappable pin numbers.
SWAP_FAMILIES = (
    (
        r'74\w*595',
        'shift-register outputs QA..QH (firmware bit map)',
        {'outputs': ('15', '1', '2', '3', '4', '5', '6', '7')},
    ),
    (
        r'74\w*165',
        'shift-register parallel inputs D0..D7 (firmware bit map)',
        {'inputs': ('11', '12', '13', '14', '3', '4', '5', '6')},
    ),
    (
        r'74\w*(?:08|32|00|86)\b|74\w*(?:08|32|00|86)[A-Z]',
        'quad 2-input gate inputs',
        {'gate1': ('1', '2'), 'gate2': ('4', '5'), 'gate3': ('9', '10'), 'gate4': ('12', '13')},
    ),
)

NET_IN_BRACKETS = re.compile(r'\[([^\]]+)\]')


# ---- Part 5: route quality of power nets ----
#
# The width audits above say how much of a net is at its preferred width; they cannot tell a 12 mm run from an 81 mm
# detour at the same width. route_quality measures the shape of the copper itself. It is pure: plain data in, plain
# data out, so the KiCad worker (pads read through pcbnew) and `pcbdc quality` (pads read from the board's text,
# Part 6) give the same numbers.
#
#   tracks  {net name: [(x1, y1, x2, y2, width_nm, layer index)]}      as for the audits above
#   pads    [dict(component, net, x, y, w, h)]                          nm; the copper rectangle, net '' when none
#   vias    {net name: [(x, y) of each via]}

QUALITY_NEAR_MM = 1.5  # a narrow piece within this distance of a pad of its net is a legitimate neck
QUALITY_SHORT_MM = 0.3  # a piece shorter than this is a stub or a joint left behind by an edit
QUALITY_BETWEEN_MM = 3.0  # pads of one component further apart than this have no 'between'
QUALITY_WEIGHTS = dict(step=0.5, short=0.3, between=5.0)  # mm of score per width step, short piece, passage
SIGNAL_DETOUR = 1.5  # a signal may be this much longer than its spanning tree before the excess is priced


def route_quality(
    design: Design,
    tracks: Mapping[str, Sequence[Segment]],
    pads: Sequence[Mapping[str, Any]],
    vias: Mapping[str, Sequence[tuple[float, float]]] | None = None,
) -> Report:
    """How good the routed copper of every net with a preferred width wider than its minimum is.

    Per net (a name in `nets`): length_mm, reference_mm (rectilinear minimum spanning tree over the net's pad
    centres, Prim, Manhattan distance), detour (length / reference), wide_share (length at or above the preferred
    width), narrow_far_mm (length below the preferred width further than 1.5 mm from every pad rectangle of the net:
    a neck in the open; sampled every 0.1 mm), width_steps (joints where tracks of different widths meet),
    short_pieces (under 0.3 mm), between_pads (track pieces that cross the segment joining two pad centres of one
    other component, both pads on other nets and at most 3 mm apart; joined pieces are one place; mounting holes
    without copper are not pads here), vias and min_width_mm. A number that needs tracks or two pads is None without them.
    Narrow track that serves only light pads (light_track) is meant to be narrow: it is reported as light_mm, counts
    in the length and the passages, and is left out of wide_share, narrow_far_mm and width_steps.

    `signals` has length_mm, reference_mm and detour of every other routed net with two pads or more and no plane:
    a power net laid straight at the price of signals looping round the board is not a good result.

    `score` (lower is better; a ranking aid, not a physical quantity) is the sum over nets of
        (detour - 1) * reference_mm  +  narrow_far_mm  +  0.5 * width_steps  +  0.3 * short_pieces
        +  5 * between_pads
    where the first term counts only above 1, plus signal_excess_mm: the sum over `signals` of the length above
    1.5 * reference_mm (ordinary signals bend round parts, so only a clear detour is priced). It prices detours in
    the millimetres they waste and the other defects in about the millimetres of copper they cost; `worst` and
    `worst_signal` name the power net and the signal with the largest detour."""
    vias = vias or {}
    light = light_pins(design)
    planes = {p['net'] for p in design.get('planes') or ()}
    rows, signals = {}, {}
    for i, net in enumerate(design['nets']):
        name = net['name']
        if (net.get('preferred_width_nm') or 0) > (net.get('width_nm') or 0):
            rows[name] = _net_quality(name, net['preferred_width_nm'], tracks, pads, vias, light)
        elif i not in planes and tracks.get(name):
            length, reference, detour = _detour(tracks[name], _pad_centres(name, pads))
            if detour is not None:
                signals[name] = dict(length_mm=length, reference_mm=reference, detour=detour)
    excess = sum(max(0.0, r['length_mm'] - SIGNAL_DETOUR * r['reference_mm']) for r in signals.values())
    score = sum(_net_score(r) for r in rows.values()) + excess

    def worst(found):
        seen = [(r['detour'], n) for n, r in found.items() if r['detour'] is not None]
        return max(seen)[1] if seen else None

    return dict(nets=rows, signals=signals, score=round(score, 3), signal_excess_mm=round(excess, 3),
                worst=worst(rows), worst_signal=worst(signals))  # fmt: skip


def _net_score(row: Mapping[str, Any]) -> float:
    excess = max(0.0, (row['detour'] or 1.0) - 1.0) * row['reference_mm'] if row['reference_mm'] else 0.0
    w = QUALITY_WEIGHTS
    return (
        excess
        + row['narrow_far_mm']
        + w['step'] * row['width_steps']
        + w['short'] * row['short_pieces']
        + w['between'] * row['between_pads']
    )


def _pad_centres(name, pads) -> list[tuple[int, int]]:
    return sorted({(round(p['x']), round(p['y'])) for p in pads if p['net'] == name})


def _detour(segments, centres) -> tuple[float, float, float | None]:
    """(length mm, spanning tree of the pad centres mm, length / tree or None)."""
    length = sum(segment_length(s) for s in segments) / 1e6
    reference = _manhattan_tree(centres) / 1e6
    return round(length, 3), round(reference, 3), round(length / reference, 3) if reference and segments else None


def _net_quality(name, preferred_nm, tracks, pads, vias, light) -> Report:
    segments = tracks.get(name, ())
    mine = [p for p in pads if p['net'] == name]
    centres = _pad_centres(name, pads)
    length, reference, detour = _detour(segments, centres)
    counted, spared = split_light(name, preferred_nm, tracks, pads, vias, light)
    share, _, _ = width_fraction(counted, preferred_nm)
    ends = defaultdict(set)
    for s in counted:
        ends[(round(s[0], -3), round(s[1], -3), s[5])].add(s[4])
        ends[(round(s[2], -3), round(s[3], -3), s[5])].add(s[4])
    return dict(
        length_mm=length,
        reference_mm=reference,
        detour=detour,
        wide_share=None if share is None else round(share, 4),
        light_mm=round(sum(segment_length(s) for s in spared) / 1e6, 3),
        narrow_far_mm=round(_narrow_far(counted, preferred_nm, mine), 3),
        width_steps=sum(len(w) - 1 for w in ends.values()),
        short_pieces=sum(1 for s in segments if segment_length(s) < QUALITY_SHORT_MM * 1e6),
        between_pads=_between_pads(name, segments, pads),
        vias=len(vias.get(name, ())),
        min_width_mm=round(min(s[4] for s in segments) / 1e6, 3) if segments else None,
        pads=len(centres),
        preferred_width_mm=preferred_nm / 1e6,
    )


def _manhattan_tree(points: Sequence[tuple[float, float]]) -> float:
    """Length of the minimum spanning tree of the points under the Manhattan distance (Prim, O(n^2))."""
    if len(points) < 2:
        return 0.0
    best = [abs(p[0] - points[0][0]) + abs(p[1] - points[0][1]) for p in points]
    done = {0}
    total = 0.0
    for _ in range(len(points) - 1):
        k = min((i for i in range(len(points)) if i not in done), key=lambda i: best[i])
        total += best[k]
        done.add(k)
        for i, p in enumerate(points):
            best[i] = min(best[i], abs(p[0] - points[k][0]) + abs(p[1] - points[k][1]))
    return total


def _rect_distance(x: float, y: float, p: Mapping[str, Any]) -> float:
    """Distance from a point to a pad rectangle (0 inside it)."""
    return math.hypot(max(abs(x - p['x']) - p['w'] / 2, 0.0), max(abs(y - p['y']) - p['h'] / 2, 0.0))


def _narrow_far(segments, preferred_nm, own_pads) -> float:
    """mm of narrow track further than QUALITY_NEAR_MM from every own pad rectangle, sampled every 0.1 mm."""
    near, step = QUALITY_NEAR_MM * 1e6, 1e5
    total = 0.0
    for s in segments:
        if s[4] >= preferred_nm:
            continue
        n = max(1, math.ceil(segment_length(s) / step))
        far = sum(
            all(_rect_distance(s[0] + (s[2] - s[0]) * (k + 0.5) / n, s[1] + (s[3] - s[1]) * (k + 0.5) / n, p) > near
                for p in own_pads)
            for k in range(n)
        )  # fmt: skip
        total += segment_length(s) * far / n
    return total / 1e6


def _crosses(a, b, c, d) -> bool:
    """True when the segments ab and cd cross at a point inside both (touching ends do not count)."""

    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def _pad_gap(p: Mapping[str, Any], q: Mapping[str, Any]) -> float:
    """Clear distance between two pad rectangles (0 when they touch or overlap)."""
    return math.hypot(
        max(abs(p['x'] - q['x']) - (p['w'] + q['w']) / 2, 0.0), max(abs(p['y'] - q['y']) - (p['h'] + q['h']) / 2, 0.0)
    )


def _between_pads(name, segments, pads) -> int:
    """Places where the net's copper passes between two pads of one component that are both on other nets and
    at most QUALITY_BETWEEN_MM apart (further apart, a track crosses the part, it is not between its pads). Pieces
    that share an end and cross the same component are one place."""
    parts = defaultdict(list)
    for p in pads:
        if p['net'] != name and p.get('copper', True):
            parts[p['component']].append(p)
    count = 0
    for group in parts.values():
        pairs = [
            ((a['x'], a['y']), (b['x'], b['y']))
            for i, a in enumerate(group)
            for b in group[i + 1 :]
            if _pad_gap(a, b) <= QUALITY_BETWEEN_MM * 1e6
        ]
        hits = [s for s in segments if any(_crosses(s[:2], s[2:4], a, b) for a, b in pairs)]
        joined = list(range(len(hits)))  # union-find over pieces that touch end to end

        def root(i):
            while joined[i] != i:
                i = joined[i]
            return i

        for i, s in enumerate(hits):
            for j in range(i):
                if s[5] == hits[j][5] and {tuple(s[:2]), tuple(s[2:4])} & {tuple(hits[j][:2]), tuple(hits[j][2:4])}:
                    joined[root(i)] = root(j)
        count += len({root(i) for i in range(len(hits))})
    return count


# ---- Part 6: the same measure from a saved board's text ----
#
# `pcbdc quality` measures run directories without KiCad: the board file is S-expression text, and the pad
# positions follow from each footprint's position and rotation (KiCad rotates counter-clockwise on a y-down page).


def read_board_text(text: str, layers: Sequence[str] = ()) -> Report:
    """{tracks, vias, pads} (the inputs of route_quality, nm) from the text of a .kicad_pcb. `layers` lists the
    copper layer names whose index a track carries; names not listed are numbered in order of appearance."""
    root = _sexp(text)
    index = {n: i for i, n in enumerate(layers)}
    names = {}  # net number -> name, for files that number their nets
    for n in _children(root, 'net'):
        if len(n) > 2:
            names[n[1]] = n[2]

    def net_of(node):
        n = _child(node, 'net')  # (net "NAME") or (net 3 "NAME") on a pad, (net 3) on a track in older files
        return '' if n is None else n[2] if len(n) > 2 else names.get(n[1], n[1])

    def nm(value):
        return round(float(value) * 1e6)

    tracks, vias, pads = defaultdict(list), defaultdict(list), []
    for kind in ('segment', 'arc'):  # an arc counts along its chord, as in the worker
        for s in _children(root, kind):
            a, b, layer = _child(s, 'start'), _child(s, 'end'), _child(s, 'layer')[1]
            tracks[net_of(s)].append(
                (nm(a[1]), nm(a[2]), nm(b[1]), nm(b[2]), nm(_child(s, 'width')[1]), index.setdefault(layer, len(index)))
            )
    for v in _children(root, 'via'):
        at = _child(v, 'at')
        vias[net_of(v)].append((nm(at[1]), nm(at[2])))
    for fp in _children(root, 'footprint'):
        at = _child(fp, 'at')
        angle = float(at[3]) if len(at) > 3 else 0.0
        ref = next((p[2] for p in _children(fp, 'property') if p[1] == 'Reference'), '')
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        for p in _children(fp, 'pad'):
            pa, size = _child(p, 'at'), _child(p, 'size')
            x, y = float(pa[1]), float(pa[2])
            turn = math.radians(float(pa[3]) if len(pa) > 3 else 0.0)  # a pad's angle is absolute in the file
            w, h = float(size[1]), float(size[2])
            pads.append(
                dict(
                    component=ref,
                    number=p[1],
                    net=net_of(p),
                    x=nm(float(at[1]) + x * c + y * s),
                    y=nm(float(at[2]) - x * s + y * c),
                    w=nm(abs(w * math.cos(turn)) + abs(h * math.sin(turn))),
                    h=nm(abs(w * math.sin(turn)) + abs(h * math.cos(turn))),
                    copper=p[2] != 'np_thru_hole',
                )
            )
    return dict(tracks=dict(tracks), vias=dict(vias), pads=pads)


def _sexp(text: str) -> list:
    """The first S-expression of the text as nested lists of strings (quotes removed)."""
    stack: list = [[]]
    for token in re.findall(r'"(?:\\.|[^"\\])*"|[()]|[^\s()]+', text):
        if token == '(':
            stack.append([])
        elif token == ')':
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(token[1:-1] if token[0] == '"' else token)
    return stack[0][0]


def _children(node, name):
    return [c for c in node if isinstance(c, list) and c and c[0] == name]


def _child(node, name):
    found = _children(node, name)
    return found[0] if found else None
