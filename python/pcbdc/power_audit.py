# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The power audit: does the saved power copper carry the currents the board declares?

From the board's declared power tree (sources, converters, loads with their currents per operating mode, the
copper branches between them) the audit finds the saved copper of every branch and gives upper bounds on the
voltage drop to every load and the IPC-2221 temperature rise of every track, via and neck on the way. The
compiler and the run use the same currents to size power tracks before routing.

  audit_power(board, design)       the audit of a saved board: one verdict per power requirement
  ConductorGraph                   the saved copper of the board as a resistor graph

The declared power tree's currents per operating mode (power_forests, mode_flows) and the IPC-2221 formulas live
in physical.py, so that the compiler can use them too; they are imported here under the same names. The
formulas are useful on their own, for example to size a track before routing:

    from pcbdc.physical import ipc2221_current, ipc2221_width

    ipc2221_width(2.0, rise_c=20, thickness_m=35e-6, external=True)   # nm of track for 2 A on an outer layer
    ipc2221_current(1e-3 * 35e-6, rise_c=20, external=True)           # A through 1 mm of 35 um copper

Formulas work in SI units (m, ohm, A, degrees C); board coordinates and widths are in nanometres.

This file is used from two Python interpreters. `kicad_worker.py` imports it by its bare name under KiCad's
own Python, where only the standard library and `pcbnew` exist, so nothing else is imported at module level:
`pcbnew` is imported inside the functions that need the board, and physical.py (standard library only) by its
bare name there too.

Parts
  1. Formulas: resistance bounds of copper objects
  2. The power audit: audit_power and its steps, the wording of its verdicts
  3. The saved copper as a resistor graph: ConductorGraph, pours as strips
"""

from __future__ import annotations

import heapq
import json
import math
import time
from collections import defaultdict
from types import SimpleNamespace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from typing import Any, Tuple, Union

    import pcbnew

    from pcbdc.board import Report
    from pcbdc.compiler import Design

    Vertices = Sequence[Tuple[float, float]]  # the corners of an outline or a hole
    Piece = Tuple[Vertices, Sequence[Vertices]]  # one filled piece of a zone: (outline, holes)
    Conductor = Union[pcbnew.PCB_TRACK, pcbnew.PCB_VIA, pcbnew.PAD]  # a copper object of the saved board

# The formulas and the currents of the power tree live in physical.py, which also loads under KiCad's own Python.
if __package__:
    from pcbdc.physical import (
        ipc2221_current,
        ipc2221_rise,
        ipc2221_width,
        mode_flows,
        net_current_bounds,
        positive,
        power_forests,
        rating,
        storage_sinks,
        superposition_bounds,
        trunk_flows,
        trunk_overrides,
    )
else:  # imported by bare name beside kicad_worker.py
    from physical import (
        ipc2221_current,
        ipc2221_rise,
        ipc2221_width,
        mode_flows,
        net_current_bounds,
        positive,
        power_forests,
        rating,
        storage_sinks,
        superposition_bounds,
        trunk_flows,
        trunk_overrides,
    )

# ---- Part 1: formulas ----


COPPER_K = 390.0  # W/(m K), thermal conductivity of copper

# Overlap contacts narrower than this stay unmodeled rather than becoming shorts.
NECK_FLOOR_M = 25e-6


def track_resistance(rho: float, length: float, width: float, thickness: float) -> float:
    """Strip between its end cross-sections. Chains meet at exact endpoint
    junctions, so end caps are not traversed; a bend measured along its
    centerline overcounts the corner, keeping this an upper bound."""
    return rho * length / (width * thickness)


def width_step_resistance(rho: float, first: float, second: float, thickness: float) -> float:
    """Spreading bound where tracks of different widths meet: a narrow strip
    continued for one wide width lies inside the wide copper (Rayleigh)."""
    return 0.0 if first == second else rho * max(first, second) / (min(first, second) * thickness)


def neck_resistance(rho: float, area: float, diagonal: float, thickness: float) -> float:
    """Convex overlap: width >= area/diagonal, length <= diagonal, plus one sheet
    square for the lateral offset from the contact to the conductor centerline."""
    return rho * diagonal * diagonal / (area * thickness) + rho / thickness


def via_resistance(
    rho: float, height: float, drill: float, diameter: float, plating: float, thickness: float, min_width: float
) -> float:
    """Thomson bound for a through via entered and left at single contacts.

    Constructed flow: on each layer the contact (at least min_width wide across
    the ring) spreads tangentially both ways around the annular ring of width a
    and mean circumference C, entering the barrel uniformly; the barrel carries
    it uniformly over the board height. Tangential energy rho*C/(12*a*t), radial
    rho*a/(C*t) and a contact constriction rho*a/(w*t) per layer, plus the
    barrel rho*h/(pi*d*p). Any valid flow bounds the effective resistance."""
    annulus = (diameter - drill) / 2
    if annulus <= 0:
        raise ValueError('Unsupported via annulus model')
    mean = math.pi * (diameter + drill) / 2
    ring = rho / thickness * (mean / (12 * annulus) + annulus / mean + annulus / min_width)
    return rho * height / (math.pi * drill * plating) + 2 * ring


def terminal_pad_resistance(rho: float, length: float, width: float, thickness: float) -> float:
    """An SMD pad at a path end: the device lead is soldered over the pad, so
    current needs at most the pad's diagonal at its narrow width to reach the
    lead (no annular detour; the pad is not traversed to a third contact)."""
    return rho * math.hypot(length, width) / (min(length, width) * thickness)


# ---- Part 2: the power audit ----
#
# A board declares its power tree: sources, converters, loads with their currents per operating mode, and
# the copper branches between them. The audit finds the saved copper of every branch and bounds its
# voltage drop and its temperature rise. It is a lumped conductor model, not a device-loss, thermal or
# return-path solver. A path charges the full resistance of every conductor object it passes through and
# uses a bound on all declared current, rather than assuming that parallel tracks or vias share it. A
# bound that exceeds its limit is therefore inconclusive, not proof of an excessive drop; missing copper
# is a failure.
#
# audit_power runs these steps for every tree and operating mode (MODE_STEPS, defined after the steps):
#   declared_currents   node currents and voltages from the declaration, the current bound of every net
#   net_entries         where current enters each net; superposition bounds on single-entry nets
#   drop_bounds         one copper path per branch and the drop bound of every node
#   carried_currents    the current through every copper object on those paths (trunk/branch model)
#   rate_ampacity       samples of the ampacity requirements
#   judge_load_drops    samples of the load-tolerance requirements
#   record_case         the case row of the report
# and then gives every power requirement its verdict from the collected samples (PowerAudit.verdict).

POWER_LIMITATIONS = (
    'Same-net vias within 1.5 mm of each other are treated as parallel barrels (resistance and ampacity).',
    'Necks up to 3 mm long are bounded by axial conduction with half the allowed rise and share current across a '
    "part's parallel pins; sharing assumes those pins are joined by the device and by copper.",
    'Sufficient bound in a lumped copper-object model; device voltage losses, return-path loss and '
    'thermal/current-density qualification are separate.',
    'Overlap contacts use a conservative convex-neck bound (width >= area / bbox diagonal, length = bbox '
    'diagonal); necks under 25 um stay unmodeled. Filled zones count only as straight strips (3 to 0.5 mm wide) '
    'wholly inside the fill between each contact and its 8 nearest same-net vias (pads when solidly connected); '
    'other zone paths stay unmodeled, so such a path remains unverified even if KiCad connects it.',
    'Exceeding a conservative bound is inconclusive; it is not a measured voltage-drop failure.',
    'Ampacity uses a trunk/branch model: each copper object on a branch path is rated against the summed current '
    'of every branch whose chosen (cheapest-resistance) path passes through it in the same mode, maximised over '
    'modes; a branch already counted through a same-net upstream branch is not added again. One path per branch '
    'is used, so where parallel copper exists the whole current is charged to the chosen path (conservative) and '
    'the parallel copper is left unrated. A board power_trunk override (amps or diversity) replaces the summed '
    'current on shared copper and is reported.',
    'Energy conservation at input-limited converters (charger IINDPM): copper fed only from the limited output '
    'carries at most its capped current; a charge (storage) sink, recognised by a reverse converter declared in '
    'another tree, takes only the cap left after the other loads, and any load excess is charged from the second '
    'source through the sink input pins, not through the converter output. Currents use nominal source voltages; '
    'a lower cell/VSYS voltage raises converter input currents proportionally and is not evaluated.',
    'Load drops use a superposition bound on each single-entry net: drop_k <= sum_j I_j min(R_k, R_j), with R the '
    'explicit path bound from the net entry (transfer resistance <= driving-point resistance). Authored branch '
    'envelopes still bound their own branches. Nets with several entries or mixed layer sets fall back to '
    'charging each conductor the net KCL current bound.',
)


def audit_power(board: pcbnew.BOARD, design: Design) -> Report:
    """Bound voltage drop and ampacity of the declared power tree on the saved board.

    board: the pcbnew board (worker side). design: the compiled design. Returns the 'power' section of the
    inspection: a verdict per power requirement with its samples, one case per tree and mode, the model's
    limitations, and `segment_currents` (the current and required width of every track on a branch path),
    which the width audits consume. status is 'not-required' without power requirements, 'unsupported-model'
    when the declaration cannot be evaluated, else 'model-bounds-pass' or 'checked-incomplete'."""
    start = time.perf_counter()
    requirements = [
        r for r in json.loads(design['intent_json']).get('requirements', []) if r.get('check') == 'power-audit'
    ]
    if not requirements:
        return dict(status='not-required', requirements=[], seconds=time.perf_counter() - start)
    result = dict(version=1, status='unverified', requirements=[], cases=[], limitations=list(POWER_LIMITATIONS))
    try:
        audit = PowerAudit(board, design, requirements, result)
        for name, tree in sorted(audit.model['trees'].items()):
            case = audit.open_tree(name, tree)
            for mode in tree['modes']:
                case.mode = mode
                for step in MODE_STEPS:
                    step(audit, case)
        audit.report_copper()
        for requirement in requirements:
            result['requirements'].append(audit.verdict(requirement))
        result['status'] = (
            'model-bounds-pass'
            if result['requirements'] and all(r['status'] == 'pass' for r in result['requirements'])
            else 'checked-incomplete'
        )
    except (ValueError, KeyError, TypeError) as error:
        result.update(
            status='unsupported-model',
            diagnostic=str(error),
            requirements=[dict(id=r['id'], status='unsupported', reason=str(error)) for r in requirements],
        )
    result['seconds'] = time.perf_counter() - start
    return result


class PowerAudit:
    """What one audit_power run knows and collects across trees and modes.

    model, intent      the declared power forest and the design's intent
    graphs             {(copper temperature, via plating): ConductorGraph} of the saved copper
    pad_nets           {(reference, pin number): {net name}}
    samples            {requirement id: [judged sample]}, filled by the mode steps
    segment_flow       {copper object: the largest current it carries in any tree and mode}
    objects_seen       {ampacity requirement id: {(tree, copper object): its worst rating}}
    """

    def __init__(self, board: pcbnew.BOARD, design: Design, requirements: list[Report], result: Report) -> None:
        self.board, self.design, self.requirements, self.result = board, design, requirements, result
        (model_sha, model), intent = power_forests(design)
        self.model, self.intent = model, intent
        result['frozen_input_sha256'] = model_sha
        self.graphs = {}
        self.samples = defaultdict(list)
        self.matched_tolerances = set()
        self.ampacity_items = intent.get('ampacity', [])
        self.sinks = storage_sinks(model)
        self.trunks = trunk_overrides(intent)
        result['trunk_overrides'] = [dict(net=k, **v) for k, v in sorted(self.trunks.items())]
        # Router minima outside pad necks (derived from this budget or set by the board): what the copper was held to.
        if intent.get('trunk_minimums'):
            result['trunk_minimums'] = trunk_minimum_table(intent['trunk_minimums']['nets'])
        if intent.get('branch_currents'):
            result['branch_currents'] = branch_current_table(intent['branch_currents']['nets'])
        self.segment_flow = {}
        self.objects_seen = defaultdict(dict)
        self.tree_ratings = {}
        self.geometry = None
        self.modeled_pins = {
            (n['pin']['ref'], n['pin']['pin']) for tree in model['trees'].values() for n in tree['nodes']
        }
        result['material_model'] = dict(
            rho_20_ohm_m=1.7241e-8,
            temperature_coefficient_per_c=0.00393,
            copper_thickness_nm=[l['copper_thickness_nm'] for l in design['layers']],
            scope='Declared stackup and power environment; not measured fabrication values',
        )
        net_names = {i: n['name'] for i, n in enumerate(design['nets'])}
        self.pad_nets = defaultdict(set)
        for p in design['pads']:
            self.pad_nets[(design['components'][p['component']]['reference'], p['number'])].add(
                net_names.get(p.get('net', -1))
            )
        for ref, pin in self.modeled_pins:
            nets = self.pad_nets[(ref, pin)]
            if len(nets) != 1 or None in nets:
                raise ValueError('Power node has no unique physical net: ' + ref + '.' + pin)

    def open_tree(self, name: str, tree: Mapping[str, Any]) -> SimpleNamespace:
        """Validate one tree, build (or reuse) the conductor graph for its copper temperature and via
        plating, and return the case that the mode steps fill for each of its modes."""
        if not tree.get('modes') or len(set(tree['modes'])) != len(tree['modes']):
            raise ValueError('Missing or repeated power operating mode')
        env = tree['environment']
        temperature = positive(env['max_c'], 'maximum copper temperature', True)
        plating = positive(env['via_plating_mm'], 'minimum via plating')
        material = (temperature, plating)
        if material not in self.graphs:
            self.graphs[material] = ConductorGraph(self.board, self.design, *material, self.modeled_pins)
        graph = self.graphs[material]
        self.geometry = self.geometry or graph
        self.tree_ratings[name] = [rating(env, item)[1:] for item in self.ampacity_items] or [rating(env, {})[1:]]
        return SimpleNamespace(
            name=name, tree=tree, env=env, graph=graph, temperature=temperature, plating=plating, mode=None
        )

    def report_copper(self) -> None:
        """After all modes: the per-track currents for the width audits and a summary of each graph."""
        result = self.result
        result['segment_currents'] = (
            segment_requirements(self.geometry, self.segment_flow, self.tree_ratings) if self.geometry else []
        )
        result['contact_models'] = [
            dict(
                temperature_c=temperature,
                via_plating_mm=plating,
                conductors=len(graph.items),
                modeled_direct_contacts=sum(map(len, graph.adjacency.values())),
                neck_bounded_contacts=len(graph.neck),
                max_neck_resistance_ohm=max(graph.neck.values(), default=0.0),
                unmodeled_direct_contacts=[list(pair) for pair in sorted(graph.unmodeled_contacts)],
            )
            for (temperature, plating), graph in sorted(self.graphs.items())
        ]

    def verdict(self, requirement: Mapping[str, Any]) -> Report:
        """The report row of one power requirement: pass only when it has samples, every sample is
        sufficient and every load tolerance that names it matched a power node."""
        intent, trunks = self.intent, self.trunks
        cases = self.samples[requirement['id']]
        # A requirement applies to the modes whose tree contains its nodes
        # (e.g. host-output VBUS exists only in host modes); every applicable
        # target in every such mode must be sufficient.
        covered = {(c['tree'], c['mode']) for c in cases}
        unmatched = [
            t
            for i, t in enumerate(intent.get('load_tolerances', []))
            if t.get('requirement') == requirement['id'] and i not in self.matched_tolerances
        ]
        status = 'pass' if cases and not unmatched and all(c['status'] == 'sufficient' for c in cases) else 'unverified'
        is_ampacity = requirement['id'] in {a['id'] for a in self.ampacity_items}
        summary = (
            trunk_summary(cases, list(self.objects_seen[requirement['id']].values()), trunks) if is_ampacity else None
        )
        if unmatched:
            reason = 'Load tolerances match no power node: ' + ', '.join(
                str(t.get('pin') or t.get('net') or t.get('loads_at_v')) for t in unmatched
            )
        elif status == 'pass':
            reason = (
                'Sufficient declared-current copper-drop bound'
                if not is_ampacity
                else (
                    'Every power branch within the IPC-2221 ampacity bound (trunk copper charged the summed current '
                    'of the branches through it)'
                )
                + (' ; trunk override on ' + ', '.join(summary['overrides_used']) if summary['overrides_used'] else '')
            )
        else:
            bad = [c for c in cases if c['status'] != 'sufficient']
            split = (
                f'; failing trunk {summary["failing_trunk_samples"]}, branch {summary["failing_branch_samples"]}'
                if summary
                else ''
            )
            reason = (
                (
                    'Explicit copper paths or a sufficiently tight voltage-drop bound are missing'
                    if not all('allowed_a' in c for c in bad)
                    else 'Power copper below the ampacity bound'
                )
                + ' ('
                + str(len(bad))
                + ' of '
                + str(len(cases))
                + ' samples'
                + split
                + ')'
                + worst_sample(bad)
            )
        row = dict(
            id=requirement['id'],
            status=status,
            reason=reason,
            covered_cases=len(covered),
            required_cases=len(covered),
            samples=cases,
        )
        if summary:
            row['trunk_branch'] = summary
        return row


# The steps. Each takes the audit and the case of one tree and mode and adds its results to the case.


def declared_currents(audit: PowerAudit, case: SimpleNamespace) -> None:
    """Currents and voltages of every node from the declaration, the net of every node and the largest
    current any conductor of each net can carry (net_bound)."""
    tree, pad_nets = case.tree, audit.pad_nets
    supply = {}
    nodes, incoming, order, currents, voltages, bound, capacity = mode_flows(
        tree, case.mode, audit.sinks.get(case.name), supply
    )
    node_net = {key: next(iter(pad_nets[(node['pin']['ref'], node['pin']['pin'])])) for key, node in nodes.items()}
    net_bound = net_current_bounds(tree, incoming, currents, node_net)
    # Load excess over a capped entry enters from the storage sink's second source (same net).
    shortfalls = {key: item['shortfall_a'] for key, item in supply['storage'].items() if item['shortfall_a'] > 1e-12}
    for key, amps in shortfalls.items():
        net_bound[node_net[key]] = net_bound.get(node_net[key], 0.0) + amps
    case.supply, case.nodes, case.incoming, case.order = supply, nodes, incoming, order
    case.currents, case.voltages, case.bound, case.capacity = currents, voltages, bound, capacity
    case.node_net, case.net_bound, case.shortfalls = node_net, net_bound, shortfalls


def net_entries(audit: PowerAudit, case: SimpleNamespace) -> None:
    """Per net: the node(s) where current enters, what every node withdraws, and for a net with a single
    entry and one layer set the superposition bound of the drop from the entry to each node (case.local)."""
    tree, graph, nodes, incoming = case.tree, case.graph, case.nodes, case.incoming
    currents, node_net = case.currents, case.node_net
    # Per net: entry node(s), copper layer sets and per-node withdrawals.
    entries = defaultdict(list)
    net_layers = defaultdict(set)
    withdrawal = defaultdict(float)
    for key in nodes:
        branch = incoming.get(key)
        if branch is None or branch.get('kind') == 'converter':
            entries[node_net[key]].append(key)
        else:
            net_layers[node_net[key]].add(tuple(branch['layers']))
        same = sum(currents[b['to']] for b in tree['branches'] if b['from'] == key and b.get('kind') != 'converter')
        withdrawal[key] = currents[key] - same
    local = {}
    methods = {}
    for net, heads in entries.items():
        members = [k for k in nodes if node_net[k] == net]
        if len(heads) == 1 and len(net_layers[net]) <= 1:
            head = heads[0]
            layers = list(next(iter(net_layers[net]))) if net_layers[net] else None
            resistance = {
                k: (0.0 if k == head else graph.path(nodes[head]['pin'], nodes[k]['pin'], layers)['resistance_ohm'])
                for k in members
            }
            local.update(superposition_bounds(resistance, {k: withdrawal[k] for k in members}))
            methods[net] = 'superposition'
        else:
            methods[net] = 'kcl-bound'
    case.entries, case.local, case.methods = entries, local, methods


def drop_bounds(audit: PowerAudit, case: SimpleNamespace) -> None:
    """Walk the tree from its sources: find the copper path of every wire branch (its witness) and bound
    the voltage drop of every node (case.drops; case.kcl holds the plain per-branch bound)."""
    graph, nodes, incoming, currents = case.graph, case.nodes, case.incoming, case.currents
    node_net, net_bound, entries, local, methods = case.node_net, case.net_bound, case.entries, case.local, case.methods
    bound = case.bound
    drops = {}
    kcl = {}
    paths = []
    branch_rows = {}
    for key in reversed(case.order):
        branch = incoming.get(key)
        if branch is None:
            drops[key] = kcl[key] = 0
            continue
        previous = drops.get(branch['from'])
        old = kcl.get(branch['from'])
        if branch.get('kind') == 'converter':
            # Only copper loss is assessed; preserve nominal voltage
            # conversion in current propagation, not an invented Rds.
            # A voltage-changing converter regulates its output: copper
            # drop restarts at zero (its input drop is a separate target).
            drops[key] = previous if branch['input_v'] == branch['output_v'] else 0.0
            kcl[key] = old if branch['input_v'] == branch['output_v'] else 0.0
            continue
        witness = graph.path(nodes[branch['from']]['pin'], nodes[key]['pin'], branch['layers'])
        current = net_bound[node_net[key]]
        drop = current * witness['resistance_ohm'] if witness['resistance_ohm'] is not None else None
        kcl[key] = old + drop if old is not None and drop is not None else None
        if methods[node_net[key]] == 'superposition':
            head = next(h for h in entries[node_net[key]])
            base = drops.get(head) if head != key else None
            value = base + local[key] if base is not None and local.get(key) is not None else None
            envelope = branch.get('current_envelope_a')
            if value is not None and envelope:
                # An authored contact envelope still bounds its own branch.
                value = (
                    max(value, previous + envelope * witness['resistance_ohm'])
                    if previous is not None and witness['resistance_ohm'] is not None
                    else None
                )
            drops[key] = value
        else:
            drops[key] = kcl[key]
        paths.append(
            dict(
                branch=branch['id'],
                current_bound_a=current,
                global_envelope_a=bound,
                downstream_a=currents[key],
                drop_bound_v=drop,
                method=methods[node_net[key]],
                **witness,
            )
        )
        branch_rows[key] = (branch, witness, paths[-1])
    case.drops, case.kcl, case.paths, case.branch_rows = drops, kcl, paths, branch_rows


def carried_currents(audit: PowerAudit, case: SimpleNamespace) -> None:
    """Trunk/branch model: every object on a branch path carries the summed current of the branches
    through it in this mode (trunk_flows); objects are rated against that, not the branch's own current.
    Fills case.flows and raises the audit's per-object maxima (segment_flow)."""
    name, incoming, currents, node_net = case.name, case.incoming, case.currents, case.node_net
    branch_rows, entries, supply, shortfalls = case.branch_rows, case.entries, case.supply, case.shortfalls
    ancestors = {}
    for key, (branch, _, _) in branch_rows.items():
        up_keys = set()
        at = branch['from']
        while (
            incoming.get(at) is not None
            and incoming[at].get('kind') != 'converter'
            and node_net.get(incoming[at]['from']) == node_net[key]
        ):
            up_keys.add(at)
            at = incoming[at]['from']
        ancestors[key] = up_keys
    by_net = defaultdict(dict)
    for key, (_, witness, _) in branch_rows.items():
        by_net[node_net[key]][key] = witness['objects']
    flows = {}
    for net, witnesses in by_net.items():
        heads = entries.get(net, [])
        cap = sum(supply['caps'][h] for h in heads) if heads and all(h in supply['caps'] for h in heads) else None
        short = {k: v for k, v in shortfalls.items() if node_net[k] == net}
        if cap is not None:
            cap += sum(v for k, v in short.items() if k not in witnesses)  # excess entering at a head
        for okey, flow in trunk_flows(
            witnesses,
            {k: currents[k] + short.get(k, 0.0) for k in witnesses},
            ancestors,
            audit.trunks.get(net),
            cap,
            {k: v for k, v in short.items() if k in witnesses},
        ).items():
            flows[okey] = dict(flow, net=net)
            seen = audit.segment_flow.setdefault(
                okey, dict(net=net, carried_a=0.0, tree_carried={}, trunk=False, shared_by=0, override=None)
            )
            if flow['carried_a'] >= seen['carried_a']:
                seen.update(carried_a=flow['carried_a'], override=flow['override'])
            seen['tree_carried'][name] = max(seen['tree_carried'].get(name, 0.0), flow['carried_a'])
            seen['trunk'] |= flow['trunk']
            seen['shared_by'] = max(seen['shared_by'], len(flow['contributors']))
    case.flows = flows


def rate_ampacity(audit: PowerAudit, case: SimpleNamespace) -> None:
    """For every ampacity requirement: rate each copper object of each branch path at the allowed rise and
    add one sample per branch, judged at the object that is closest to (or furthest over) its limit."""
    name, mode, env = case.name, case.mode, case.env
    currents, node_net, branch_rows, flows = case.currents, case.node_net, case.branch_rows, case.flows
    for item in audit.ampacity_items:
        ambient, rise, margin = rating(env, item)
        rated_objects = _rated_objects(audit, case, item, rise, margin)
        for key, (branch, witness, row) in branch_rows.items():
            rated = [k for k in dict.fromkeys(witness['objects']) if k in rated_objects]
            if rated:
                governing = max(
                    rated,
                    key=lambda k: (
                        flows[k]['carried_a'] / max(rated_objects[k]['allowed_a'], 1e-12),
                        -rated_objects[k]['allowed_a'],
                    ),
                )
                limit = rated_objects[governing]
                flow = flows[governing]
                current_here = flow['carried_a']
            else:
                limit = flow = None
                current_here = currents[key]
            allowed = limit['allowed_a'] * (1 - margin) if limit else None
            estimate = ipc2221_rise(current_here, limit['area_m2'], limit['external']) if limit else None
            row.update(
                ampacity_a=allowed,
                ampacity_limit=limit and limit['kind'],
                ampacity_rise_c=rise,
                ampacity_current_a=current_here,
            )
            audit.samples[item['id']].append(
                dict(
                    tree=name,
                    mode=mode,
                    branch=branch['id'],
                    current_a=current_here,
                    allowed_a=allowed,
                    raw_allowed_a=limit and limit['allowed_a'],
                    rise_c=rise,
                    margin=margin,
                    ambient_c=ambient,
                    branch_current_a=currents[key],
                    net=node_net[key],
                    copper_class=None if flow is None else 'trunk' if flow['trunk'] else 'branch',
                    shared_by=None if flow is None else len(flow['contributors']),
                    summed_a=None if flow is None else flow['sum_a'],
                    override=None if flow is None else flow['override'],
                    limiting=limit
                    and dict(
                        kind=limit['kind'],
                        layer=limit['layer'],
                        external=limit['external'],
                        x_mm=limit['x_mm'],
                        y_mm=limit['y_mm'],
                        size_mm=limit['size_mm'],
                    ),
                    estimated_rise_c=estimate,
                    estimated_c=None if estimate is None else ambient + estimate,
                    status='sufficient'
                    if current_here <= 0 or (allowed is not None and current_here <= allowed)
                    else 'inconclusive',
                )
            )


def _rated_objects(audit, case, item, rise, margin):
    """{copper object: its lowest rating} over all branch paths of this mode at the allowed rise. Also keeps,
    per tree and object, the mode in which the object carries the most current (audit.objects_seen)."""
    name, mode, graph, branch_rows, flows = case.name, case.mode, case.graph, case.branch_rows, case.flows
    limits = {
        key: (graph.ampacity(witness['objects'], rise) if witness['objects'] else None)
        for key, (_, witness, _) in branch_rows.items()
    }
    rated_objects = {}
    for limit in limits.values():
        for okey, info in ((limit or {}).get('objects') or {}).items():
            if okey not in rated_objects or info['allowed_a'] < rated_objects[okey]['allowed_a']:
                rated_objects[okey] = info
    for okey, info in rated_objects.items():
        flow = flows[okey]
        record = audit.objects_seen[item['id']].setdefault(
            (name, okey), dict(tree=name, net=flow['net'], carried_a=-1.0)
        )
        if flow['carried_a'] > record['carried_a']:
            record.update(
                mode=mode,
                carried_a=flow['carried_a'],
                summed_a=flow['sum_a'],
                raw_allowed_a=info['allowed_a'],
                allowed_a=info['allowed_a'] * (1 - margin),
                copper_class='trunk' if flow['trunk'] else 'branch',
                shared_by=len(flow['contributors']),
                override=flow['override'],
                kind=info['kind'],
                layer=info['layer'],
                x_mm=info['x_mm'],
                y_mm=info['y_mm'],
                size_mm=info['size_mm'],
            )
    return rated_objects


def judge_load_drops(audit: PowerAudit, case: SimpleNamespace) -> None:
    """Compare the drop bound of every node that a load tolerance selects with its limit: one target per
    such node (case.targets) and one sample for each requirement the tolerance belongs to."""
    name, mode, nodes, voltages = case.name, case.mode, case.nodes, case.voltages
    drops, kcl, methods, node_net = case.drops, case.kcl, case.methods, case.node_net
    intent, pad_nets = audit.intent, audit.pad_nets
    targets = []
    for key, node in nodes.items():
        pin = node['pin']
        nets = pad_nets[(pin['ref'], pin['pin'])]
        selected = None
        for index, tolerance in enumerate(intent.get('load_tolerances', [])):
            if tolerance.get('sources') is not None and name not in tolerance['sources']:
                continue
            if (
                (tolerance.get('pin') == pin['ref'] + '.' + pin['pin'])
                or (tolerance.get('net') is not None and tolerance['net'] in nets)
                or (tolerance.get('loads_at_v') == voltages[key] and node['kind'] == 'load')
            ):
                selected = tolerance
                audit.matched_tolerances.add(index)
                break
        if selected is None:
            continue
        limit = positive(selected['max_drop_v'], 'load drop limit')
        value = drops[key]
        # Source capacity is reported separately (cases[].source_capacity, capacity_shortfalls); it does not
        # mask drop verdicts.
        status = 'sufficient' if value is not None and value <= limit else 'inconclusive'
        target = dict(
            node=key,
            pin=pin,
            nets=sorted(n for n in nets if n is not None),
            voltage_v=voltages[key],
            limit_v=limit,
            drop_bound_v=value,
            kcl_drop_bound_v=kcl.get(key),
            method=methods.get(node_net[key]),
            status=status,
            tolerance=selected,
        )
        targets.append(target)
        for identifier in tolerance_requirements(audit, selected):
            audit.samples[identifier].append(dict(tree=name, mode=mode, **target))
    case.targets = targets


def tolerance_requirements(audit: PowerAudit, tolerance: Mapping[str, Any]) -> list[str]:
    """The ids of the power requirements a load tolerance's samples count for: the requirement it names, or,
    when it names none, every load-drop requirement that no tolerance names (a power-audit requirement that is
    not an ampacity requirement)."""
    ids = [r['id'] for r in audit.requirements]
    if tolerance.get('requirement') is not None:
        return [i for i in ids if i == tolerance['requirement']]
    named = {t.get('requirement') for t in audit.intent.get('load_tolerances', [])}
    ampacity = {a['id'] for a in audit.ampacity_items}
    return [i for i in ids if i not in named and i not in ampacity]


def record_case(audit: PowerAudit, case: SimpleNamespace) -> None:
    """Add this tree and mode to the report, with any source asked for more than its capacity."""
    result = audit.result
    result['cases'].append(
        dict(
            tree=case.name,
            mode=case.mode,
            copper_temperature_c=case.temperature,
            via_plating_mm=case.plating,
            current_bound_a=case.bound,
            source_capacity=case.capacity,
            branches=case.paths,
            targets=case.targets,
        )
    )
    result.setdefault('capacity_shortfalls', []).extend(
        dict(tree=case.name, mode=case.mode, **c) for c in case.capacity if not c['ok']
    )


MODE_STEPS = (
    declared_currents,
    net_entries,
    drop_bounds,
    carried_currents,
    rate_ampacity,
    judge_load_drops,
    record_case,
)


def segment_requirements(
    graph: ConductorGraph, flows: Mapping[str, Any], tree_ratings: Mapping[str, Any]
) -> list[Report]:
    """Track segments on branch paths with their rating current (max over modes and trees) and the width
    that current needs on their layer (ipc2221_width, worst ampacity rating of each tree)."""
    pcb = graph.pcb
    out = []
    last = len(graph.thickness) - 1
    for key, flow in flows.items():
        item = graph.items.get(key)
        if item is None or not isinstance(item, pcb.PCB_TRACK) or isinstance(item, pcb.PCB_VIA):
            continue
        index = graph.layers.get(item.GetLayer())
        if index is None:
            continue
        required = max(
            (
                ipc2221_width(c, rise, graph.thickness[index], index in (0, last), margin)
                for tree, c in flow['tree_carried'].items()
                for rise, margin in tree_ratings.get(tree, [])
            ),
            default=0.0,
        )
        a, b = item.GetStart(), item.GetEnd()
        out.append(
            dict(
                net=flow['net'],
                x1=a.x,
                y1=a.y,
                x2=b.x,
                y2=b.y,
                layer=index,
                width_nm=item.GetWidth(),
                carried_a=round(flow['carried_a'], 4),
                required_width_nm=round(required),
                copper_class='trunk' if flow['trunk'] else 'branch',
                shared_by=flow['shared_by'],
                override=flow['override'],
            )
        )
    return out


def trunk_summary(
    cases: Sequence[Mapping[str, Any]], objects: Sequence[Mapping[str, Any]], trunks: Mapping[str, Mapping[str, Any]]
) -> Report:
    """Trunk/branch split of an ampacity requirement: failing samples per class, per-object rating
    (current = max over modes of the summed current) with the worst trunk and branch object, per net."""
    bad = [c for c in cases if c['status'] != 'sufficient']
    ratio = lambda o: o['carried_a'] / max(o['allowed_a'], 1e-12)
    out = dict(
        failing_trunk_samples=sum(c.get('copper_class') == 'trunk' for c in bad),
        failing_branch_samples=sum(c.get('copper_class') == 'branch' for c in bad),
        failing_unrated_samples=sum(c.get('copper_class') is None for c in bad),
        overrides=[dict(net=k, **v) for k, v in sorted(trunks.items())],
        overrides_used=sorted({o['net'] for o in objects if o.get('override')}),
    )
    pretty = lambda o: (
        None
        if o is None
        else dict(
            net=o['net'],
            tree=o['tree'],
            mode=o['mode'],
            carried_a=round(o['carried_a'], 4),
            allowed_a=round(o['allowed_a'], 4),
            summed_a=round(o['summed_a'], 4),
            shared_by=o['shared_by'],
            override=o['override'],
            kind=o['kind'],
            size_mm=o['size_mm'],
            layer=o['layer'],
            x_mm=o['x_mm'],
            y_mm=o['y_mm'],
        )
    )
    for cls in ('trunk', 'branch'):
        pool = [o for o in objects if o['copper_class'] == cls]
        out[cls + '_objects'] = len(pool)
        out['failing_' + cls + '_objects'] = sum(o['carried_a'] > o['allowed_a'] for o in pool)
        out['worst_' + cls] = pretty(max(pool, key=ratio, default=None))
    nets = {}
    for o in objects:
        n = nets.setdefault(
            o['net'],
            dict(
                objects=0,
                trunk_objects=0,
                failing_trunk=0,
                failing_branch=0,
                worst_ratio=0.0,
                override=trunks.get(o['net']),
            ),
        )
        n['objects'] += 1
        n['trunk_objects'] += o['copper_class'] == 'trunk'
        n['worst_ratio'] = round(max(n['worst_ratio'], ratio(o)), 3)
        if o['carried_a'] > o['allowed_a']:
            n['failing_' + o['copper_class']] += 1
    out['nets'] = dict(sorted(nets.items()))
    return out


def worst_sample(bad: Sequence[Mapping[str, Any]]) -> str:
    """'; worst: ...' for a failed power requirement: the sample furthest over its limit, with the
    net or branch, the numbers, and for ampacity the limiting object and its position."""
    try:
        amp = [c for c in bad if c.get('allowed_a') is not None and 'branch' in c]
        if amp:
            c = max(amp, key=lambda c: c['current_a'] / max(c['allowed_a'], 1e-9))
            l = c.get('limiting') or {}
            if c.get('copper_class') == 'trunk':
                l = dict(l, kind=f'trunk {l.get("kind")}' if l.get('kind') in ('track', 'neck') else l.get('kind'))
                c = dict(
                    c,
                    branch=(
                        f'{c["branch"]} (trunk of {c.get("net")} shared by {c.get("shared_by")} branches, sum '
                        f'{c.get("summed_a") or 0:.2f} A'
                    )
                    + (f', {c["override"]} override' if c.get('override') else '')
                    + ')',
                )
            what = (
                f'{l.get("size_mm")} mm {l.get("kind")} on {l.get("layer")} at ({l.get("x_mm")}, {l.get("y_mm")})'
                if str(l.get('kind')).split()[-1] in ('track', 'neck')
                else f'{l.get("kind")} (drill {l.get("size_mm")} mm) at ({l.get("x_mm")}, {l.get("y_mm")})'
            )
            return (
                f'; worst: {c["branch"]} carries {c["current_a"]:.2f} A, allowed {c["allowed_a"]:.2f} A through a '
                f'{what} [{c["tree"]}/{c["mode"]}]'
            )
        open_ = [c for c in bad if c.get('drop_bound_v') is None]
        if open_:
            c = open_[0]
            return (
                f'; no explicit copper path to {c.get("node") or c.get("branch")} on {", ".join(c.get("nets") or [])} '
                f'[{c.get("tree")}/{c.get("mode")}]'
            )
        c = max(bad, key=lambda c: c['drop_bound_v'] - c['limit_v'])
        return (
            f'; worst: {c["node"]} on {", ".join(c.get("nets") or [])}, bound {c["drop_bound_v"]:.3f} V over the '
            f'{c["limit_v"]:.2f} V limit [{c["tree"]}/{c["mode"]}]'
        )
    except (KeyError, TypeError, ValueError):
        return ''


def trunk_minimum_table(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Compact text table of trunk_minimums rows: one line per net and layer whose minimum changes routing
    (above the declared width) or that is branch-only."""
    lines = ['net | layer | branch A | trunk A | branch mm | trunk mm | applied mm | basis | branch-only']
    for r in rows:
        for layer, v in r['layers'].items():
            if v['effective'] or v['branch_only']:
                lines.append(
                    f'{r["net"]} | {layer} | {r["branch_a"]:.2f} | {r["trunk_a"]:.2f} | {v["branch_mm"]:.2f} | '
                    f'{v["trunk_mm"]:.2f} | {v["applied_mm"]:.2f} | {v["basis"]} | {"yes" if v["branch_only"] else ""}'
                )
    return lines


def branch_current_table(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Compact text table of branch_currents rows (per-pin branch currents and the width each branch needs
    per layer, the router's per-branch backbone input): one line per budgeted pin, heaviest first."""
    lines = ['net | pin | entry | branch A | min mm per layer | branch-only layers']
    for r in rows:
        root = tuple(r['root']) if r.get('root') else None
        for p in r['pins']:
            widths = ' '.join('%s %.2f' % (layer, mm) for layer, mm in p['min_mm'].items())
            kind = 'root' if root == (p['ref'], p['pin']) else ('yes' if p['entry'] else '')
            lines.append(
                '%s | %s.%s | %s | %.3f | %s | %s'
                % (r['net'], p['ref'], p['pin'], kind, p['peak_a'], widths, ' '.join(r.get('branch_only') or []))
            )
    return lines


# ---- Part 3: the saved copper as a resistor graph ----
#
# Direct contacts between objects come from KiCad's GetConnectedTracks and GetConnectedPads, not from the
# recursive GetConnectedItems, which would also join everything a filled zone touches:
# https://docs.kicad.org/doxygen/connectivity__data_8cpp_source.html


class ConductorGraph:
    """The pads, tracks and vias of the power nets as resistors joined at their physical contacts.

    Every object is charged a resistance that is at least its real one, so the cheapest path between two
    pins (`path`) bounds the real resistance from above. `ampacity` rates the objects of such a path.
    Filled zones take part only as straight strips between their contacts (`add_pour_strips`)."""

    def __init__(
        self,
        board: pcbnew.BOARD,
        design: Design,
        temperature: float,
        plating: float,
        modeled_pins: Collection[tuple[str, str]],
    ) -> None:
        import pcbnew as pcb

        self.design = design
        self.pcb = pcb
        self.pins = defaultdict(list)
        self.items = {}
        self.layers = {pcb.F_Cu: 0, pcb.B_Cu: len(design['layers']) - 1}
        self.layers.update({getattr(pcb, 'In%d_Cu' % i): i for i in range(1, len(design['layers']) - 1)})
        # Annealed copper reference at 20 C, linear temperature coefficient.
        # These are explicit model parameters, not measured fabrication values.
        self.rho = 1.7241e-8 * (1 + 0.00393 * (temperature - 20))
        if self.rho <= 0:
            raise ValueError('Unsupported copper model temperature')
        self.plating = positive(plating, 'via plating') * 1e-3
        self.height = positive(design['rules']['board_thickness_nm'], 'board thickness') * 1e-9
        self.thickness = [positive(l['copper_thickness_nm'], 'copper thickness') * 1e-9 for l in design['layers']]
        selected_nets = self._collect_conductors(board, modeled_pins)
        self._connect(board)
        self.pours = 0
        for zone in board.Zones():
            if zone.GetIsRuleArea() or zone.GetNetCode() not in selected_nets:
                continue
            solid_pads = zone.GetPadConnection() == pcb.ZONE_CONNECTION_FULL
            for layer in self.layers:
                if not zone.IsOnLayer(layer) or not zone.HasFilledPolysForLayer(layer):
                    continue
                pieces = filled_pieces(zone, layer)
                self.add_pour_strips(
                    zone.GetNetCode(), layer, pieces, self.zone_contacts(zone, layer, pieces, solid_pads)
                )

    def _collect_conductors(self, board, modeled_pins):
        """Take every pad, track and via on a net that has a modeled power pin; returns those net codes."""
        selected_nets = {
            pad.GetNetCode()
            for footprint in board.GetFootprints()
            for pad in footprint.Pads()
            if (footprint.GetReference(), pad.GetNumber()) in modeled_pins and pad.GetNetCode() > 0
        }
        for footprint in board.GetFootprints():
            for pad in footprint.Pads():
                if pad.GetNetCode() not in selected_nets:
                    continue
                key = pad.m_Uuid.AsString()
                self.items[key] = pad
                self.pins[(footprint.GetReference(), pad.GetNumber())].append(key)
        for item in board.GetTracks():
            if item.GetNetCode() in selected_nets:
                self.items[item.m_Uuid.AsString()] = item
        return selected_nets

    def _connect(self, board):
        """Join objects that KiCad reports in direct contact and give every object its resistances.
        A contact too narrow to model is recorded in unmodeled_contacts and left open."""
        board.BuildConnectivity()
        connectivity = board.GetConnectivity()
        self.adjacency = {}
        self.resistance = {}
        self.terminal = {}
        self.cache = {}
        self.unmodeled_contacts = set()
        self.neck = {}
        for key, item in self.items.items():
            neighbors = [*connectivity.GetConnectedTracks(item), *connectivity.GetConnectedPads(item)]
            direct = {
                n.m_Uuid.AsString()
                for n in neighbors
                if n.GetNetCode() == item.GetNetCode()
                and n.m_Uuid.AsString() in self.items
                and n.m_Uuid.AsString() != key
            }
            self.adjacency[key] = []
            for neighbor in sorted(direct):
                neck = self.junction(item, self.items[neighbor])
                if neck is None:
                    self.unmodeled_contacts.add(tuple(sorted((key, neighbor))))
                    continue
                self.adjacency[key].append(neighbor)
                if neck:
                    self.neck[(key, neighbor)] = neck
            self.resistance[key] = self.object_resistance(item)
            self.terminal[key] = self.terminal_resistance(item)

    def zone_contacts(
        self, zone: pcbnew.ZONE, layer: int, pieces: Sequence[Piece], solid_pads: bool
    ) -> list[tuple[str, tuple[int, int]]]:
        """(key, point) contacts of a zone layer: same-net vias, solidly connected pads and, on a trunk
        pour (a plane declared with trunk=True), track ends lying in the fill (a backbone track may land on the
        pour's layer without a via). Other zones keep via/pad contacts only."""
        pcb = self.pcb
        contacts = [
            (k, (i.GetPosition().x, i.GetPosition().y))
            for k, i in self.items.items()
            if (isinstance(i, pcb.PCB_VIA) or (solid_pads and isinstance(i, pcb.PAD)))
            and i.GetNetCode() == zone.GetNetCode()
            and i.IsOnLayer(layer)
        ]
        if zone.GetZoneName() in trunk_pour_names(self.design):
            filled = lambda p: any(_inside(p, o) and not any(_inside(p, h) for h in hs) for o, hs in pieces)
            contacts += [
                (k, (e.x, e.y))
                for k, i in self.items.items()
                if isinstance(i, pcb.PCB_TRACK)
                and not isinstance(i, pcb.PCB_VIA)
                and i.GetNetCode() == zone.GetNetCode()
                and i.GetLayer() == layer
                for e in (i.GetStart(), i.GetEnd())
                if filled((e.x, e.y))
            ]
        return contacts

    def add_pour_strips(
        self,
        net: int,
        layer: int,
        pieces: Sequence[Piece],
        contacts: Sequence[tuple[str, tuple[int, int]]],
        nearest: int = 8,
    ) -> None:
        """Zone copper as straight strips between each contact and its nearest same-net contacts: the
        widest listed strip wholly inside the fill bounds that hop by rho L / (w t) and rates its ampacity
        as a track of that width. A sufficient bound: the rest of the fill only lowers both."""
        thickness = self.thickness[self.layers[layer]]
        added = set()
        for key, at in contacts:
            others = sorted((math.hypot(p[0] - at[0], p[1] - at[1]), k, p) for k, p in contacts if k != key)[:nearest]
            for distance, other, to in others:
                pair = tuple(sorted((key, other)))
                if pair in added or distance <= 0:
                    continue
                width = next((w for w in POUR_STRIP_WIDTHS_M if strip_inside(pieces, at, to, w * 1e9)), None)
                if width is None:
                    continue
                added.add(pair)
                strip = 'pour:%d:%s:%s' % (layer, *pair)
                self.items[strip] = PourStrip(net, layer, at, to, round(width * 1e9))
                self.resistance[strip] = self.terminal[strip] = self.rho * distance * 1e-9 / (width * thickness)
                self.adjacency[strip] = list(pair)
                for k in pair:
                    self.adjacency.setdefault(k, []).append(strip)
        self.pours = getattr(self, 'pours', 0) + len(added)

    def junction(self, a: Conductor, b: Conductor) -> float | None:
        """Contact resistance between touching objects: a width-step bound at an
        exact track junction, a neck bound for an overlap, None if unmodeled."""
        if self.junction_modeled(a, b):
            track = self.pcb.PCB_TRACK
            if type(a) is track and type(b) is track and a.GetLayer() == b.GetLayer():
                return width_step_resistance(
                    self.rho, a.GetWidth() * 1e-9, b.GetWidth() * 1e-9, self.thickness[self.layers[a.GetLayer()]]
                )
            return 0.0
        return self.overlap_neck(a, b)

    def overlap_neck(self, a: Conductor, b: Conductor) -> float | None:
        # For a convex overlap region, area <= min width * diameter, so
        # area/bbox-diagonal underestimates the neck width; charging the full
        # bbox diagonal as length overestimates the neck resistance. Polygons are
        # approximated inside the true copper, which only lowers the area.
        pcb = self.pcb
        best = None
        for layer, index in self.layers.items():
            if not (a.IsOnLayer(layer) and b.IsOnLayer(layer)):
                continue
            first, second = pcb.SHAPE_POLY_SET(), pcb.SHAPE_POLY_SET()
            a.TransformShapeToPolygon(first, layer, 0, 1000, pcb.ERROR_INSIDE)
            b.TransformShapeToPolygon(second, layer, 0, 1000, pcb.ERROR_INSIDE)
            try:
                first.BooleanIntersection(second)
            except TypeError:
                first.BooleanIntersection(second, pcb.SHAPE_POLY_SET.PM_FAST)
            area = first.Area() * 1e-18
            if area <= 0:
                continue
            box = first.BBox()
            diagonal = math.hypot(box.GetWidth(), box.GetHeight()) * 1e-9
            if area / diagonal < NECK_FLOOR_M:
                continue
            value = neck_resistance(self.rho, area, diagonal, self.thickness[index])
            best = value if best is None else min(best, value)
        return best

    def junction_modeled(self, a: Conductor, b: Conductor) -> bool:
        # Tangent/edge-only overlaps can have an arbitrarily small neck. They
        # must not acquire an ideal electrical junction merely because KiCad
        # places their objects in the same connectivity cluster.
        point = lambda p: (p.x, p.y)
        is_point = lambda item: isinstance(item, (self.pcb.PAD, self.pcb.PCB_VIA))

        def distance2(p, a, b):
            dx, dy = b[0] - a[0], b[1] - a[1]
            length = dx * dx + dy * dy
            t = max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length)) if length else 0
            return (p[0] - a[0] - t * dx) ** 2 + (p[1] - a[1] - t * dy) ** 2

        if is_point(a) and is_point(b):
            p, q = point(a.GetPosition()), point(b.GetPosition())
            return (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 <= 4
        if is_point(a):
            return distance2(point(a.GetPosition()), point(b.GetStart()), point(b.GetEnd())) <= 4
        if is_point(b):
            return distance2(point(b.GetPosition()), point(a.GetStart()), point(a.GetEnd())) <= 4
        p, q, r, t = point(a.GetStart()), point(a.GetEnd()), point(b.GetStart()), point(b.GetEnd())
        cross = lambda a, b, c: (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if (
            max(min(p[0], q[0]), min(r[0], t[0])) <= min(max(p[0], q[0]), max(r[0], t[0]))
            and max(min(p[1], q[1]), min(r[1], t[1])) <= min(max(p[1], q[1]), max(r[1], t[1]))
            and cross(p, q, r) * cross(p, q, t) <= 0
            and cross(r, t, p) * cross(r, t, q) <= 0
        ):
            return True
        return min(distance2(p, r, t), distance2(q, r, t), distance2(r, p, q), distance2(t, p, q)) <= 4

    def parallel_vias(self, item: pcbnew.PCB_VIA) -> int:
        """Number of same-net vias within 1.5 mm of this via, itself included: they act as parallel barrels
        (vias stitched beside a trunk via)."""
        if not hasattr(self, '_vias'):
            self._vias = [v for v in self.items.values() if isinstance(v, self.pcb.PCB_VIA)]
        at = item.GetPosition()
        return max(
            1,
            sum(
                1
                for v in self._vias
                if v.GetNetCode() == item.GetNetCode()
                and math.hypot(v.GetPosition().x - at.x, v.GetPosition().y - at.y) <= 1.5e6
            ),
        )

    def object_resistance(self, item: Conductor) -> float:
        """Resistance charged for passing through one via, pad or track."""
        pcb = self.pcb
        if isinstance(item, pcb.PCB_VIA):
            mates = self.parallel_vias(item)
            return (
                via_resistance(
                    self.rho,
                    self.height,
                    positive(item.GetDrillValue(), 'via drill') * 1e-9,
                    item.GetWidth() * 1e-9,
                    self.plating,
                    min(self.thickness),
                    positive(self.design['rules']['track_width_nm'], 'track width') * 1e-9,
                )
                / mates
            )
        if isinstance(item, pcb.PAD):
            return self.pad_resistance(item)
        if isinstance(item, pcb.PCB_ARC):
            raise ValueError('Power arc has no resistance model')
        if not isinstance(item, pcb.PCB_TRACK) or item.GetLayer() not in self.layers:
            raise ValueError('Unsupported conductor object')
        a, b = item.GetStart(), item.GetEnd()
        width = positive(item.GetWidth(), 'track width') * 1e-9
        return track_resistance(
            self.rho, math.hypot(a.x - b.x, a.y - b.y) * 1e-9, width, self.thickness[self.layers[item.GetLayer()]]
        )

    def pad_resistance(self, item: pcbnew.PAD) -> float:
        """Resistance charged for crossing a pad from one contact to another."""
        pcb = self.pcb
        if item.GetShape() not in (
            pcb.PAD_SHAPE_CIRCLE,
            pcb.PAD_SHAPE_OVAL,
            pcb.PAD_SHAPE_RECT,
            pcb.PAD_SHAPE_ROUNDRECT,
        ):
            raise ValueError('Unsupported power pad shape')
        if item.GetAttribute() == pcb.PAD_ATTRIB_NPTH:
            raise ValueError('Unplated power pad has no barrel model')
        size = item.GetSize()
        drill = item.GetDrillSize()
        width = min(size.x, size.y) * 1e-9
        diameter = max(drill.x, drill.y) * 1e-9
        # Full pad traverse, including a conservative annular-ring detour.
        if diameter:
            width = min(size.x - drill.x, size.y - drill.y) * 1e-9 / 2
        if width <= 0:
            raise ValueError('Unsupported pad neck/annulus model')
        length = 2 * math.pi * max(size.x, size.y) * 1e-9
        if not diameter and item.GetLayer() in self.layers:
            # Surface-mount pad: one traverse of the long side through the short side, on the pad's own
            # layer, bounds any entry-to-lead path across the rectangle (entry constriction is the separate
            # neck term). A detour of 2*pi times the long side on the thinnest layer would charge a
            # 0.83 x 0.25 mm QFN pad 24 mOhm, half of a 10 mm battery branch.
            return self.rho * max(size.x, size.y) * 1e-9 / (width * self.thickness[self.layers[item.GetLayer()]])
        if diameter and item.GetAttribute() == pcb.PAD_ATTRIB_PTH and min(size.x, size.y) > max(drill.x, drill.y):
            # Plated through pad: the same construction as a via (spread around the ring into the barrel, then
            # the barrel); the soldered lead only lowers it. A full-circumference traverse through half the
            # annulus would charge a 1.7 x 2.0 mm battery-connector pad about 20 mOhm.
            return via_resistance(
                self.rho,
                self.height,
                max(drill.x, drill.y) * 1e-9,
                min(size.x, size.y) * 1e-9,
                self.plating,
                min(self.thickness),
                positive(self.design['rules']['track_width_nm'], 'track width') * 1e-9,
            )
        surface = self.rho * length / (width * min(self.thickness))
        if diameter and item.GetAttribute() == pcb.PAD_ATTRIB_PTH:
            surface += self.rho * self.height / (math.pi * min(drill.x, drill.y) * 1e-9 * self.plating)
        return surface

    def terminal_resistance(self, item: Conductor) -> float:
        # Only plain SMD pads get the soldered-lead bound; through-hole and
        # other objects keep their full traverse at a path end.
        pcb = self.pcb
        if isinstance(item, pcb.PAD) and not max(item.GetDrillSize().x, item.GetDrillSize().y):
            size = item.GetSize()
            return terminal_pad_resistance(self.rho, size.x * 1e-9, size.y * 1e-9, min(self.thickness))
        return self.resistance[item.m_Uuid.AsString()]

    def ampacity(self, objects: Sequence[str], rise: float) -> Report | None:
        """Lowest allowed current along a path and its limiting object: dict(allowed_a, kind, layer,
        external, area_m2, x_mm, y_mm, size_mm, objects), where objects holds the same per rated object.

        Tracks and vias use IPC-2221 (a via counts its plated barrel as external copper; same-net vias
        within 1.5 mm share the current). A short neck - a run of tracks under 80 % of the widest track on
        the path and at most 3 mm long, or a whole path of at most 3 mm - is not a long trace: its heat
        leaves through both ends, so it is bounded by axial conduction instead,
        rise <= I^2 rho L^2 / (8 k A^2) with half the allowed rise budgeted to the neck. A neck ending
        on a pad shares the current with the part's other pads on that net (parallel pins).
        None when the path has no track or via."""
        pcb = self.pcb
        limits = _PathLimits()
        tracks = []
        pads = []
        keys = {}
        for key in dict.fromkeys(objects):
            item = self.items[key]
            keys[id(item)] = key
            if isinstance(item, pcb.PCB_VIA):
                area = math.pi * item.GetDrillValue() * 1e-9 * self.plating
                at = item.GetPosition()
                area *= self.parallel_vias(item)
                limits.offer(
                    ipc2221_current(area, rise, True),
                    'via',
                    'via',
                    True,
                    area,
                    (at.x, at.y),
                    item.GetDrillValue(),
                    (key,),
                )
            elif isinstance(item, PourStrip):
                index = self.layers[item.layer]
                area = item.width * 1e-9 * self.thickness[index]
                limits.offer(
                    ipc2221_current(area, rise, index in (0, len(self.thickness) - 1)),
                    'pour',
                    self.design['layers'][index]['name'],
                    index in (0, len(self.thickness) - 1),
                    area,
                    ((item.a[0] + item.b[0]) / 2, (item.a[1] + item.b[1]) / 2),
                    item.width,
                    (key,),
                )
            elif type(item) is pcb.PCB_TRACK:
                tracks.append(item)
            elif isinstance(item, pcb.PAD):
                pads.append(item)
        if not tracks:
            return limits.result()
        whole, groups = self._neck_groups(tracks)
        short = set()
        for g in groups:
            length = (
                sum(math.hypot(t.GetEnd().x - t.GetStart().x, t.GetEnd().y - t.GetStart().y) for t in g['items']) * 1e-9
            )
            if not 0 < length <= 3e-3:
                continue
            thin = min(g['items'], key=lambda t: t.GetWidth() * self.thickness[self.layers[t.GetLayer()]])
            index = self.layers[thin.GetLayer()]
            area = thin.GetWidth() * 1e-9 * self.thickness[index]
            share = self._parallel_pins(g, pads)
            allowed = share * math.sqrt(8 * COPPER_K * (rise / 2) * area * area / (self.rho * length * length))
            a, b = thin.GetStart(), thin.GetEnd()
            # A track is covered by the neck model of the run at its own width level (wider members of a short run
            # at a higher level are covered there; narrower ones by their own, shorter run).
            level = max(t.GetWidth() for t in g['items'])
            covered = {id(t) for t in g['items'] if whole or abs(t.GetWidth() - level) <= 1000}
            limits.offer(
                allowed,
                'neck',
                self.design['layers'][index]['name'],
                index in (0, len(self.thickness) - 1),
                area * share,
                ((a.x + b.x) // 2, (a.y + b.y) // 2),
                thin.GetWidth(),
                [keys[i] for i in covered if i in keys],
            )
            short |= covered
        for t in tracks:
            if id(t) in short:
                continue
            index = self.layers[t.GetLayer()]
            area = t.GetWidth() * 1e-9 * self.thickness[index]
            external = index in (0, len(self.thickness) - 1)
            a, b = t.GetStart(), t.GetEnd()
            limits.offer(
                ipc2221_current(area, rise, external),
                'track',
                self.design['layers'][index]['name'],
                external,
                area,
                ((a.x + b.x) // 2, (a.y + b.y) // 2),
                t.GetWidth(),
                (keys[id(t)],),
            )
        return limits.result()

    def _neck_groups(self, tracks):
        """(whole, groups): the runs of narrow tracks on a path that are judged as necks. whole: the path
        is at most 3 mm long and is one neck. Each group is dict(ends={points}, items=[tracks])."""
        widest = max(t.GetWidth() for t in tracks)
        span = lambda t: math.hypot(t.GetEnd().x - t.GetStart().x, t.GetEnd().y - t.GetStart().y)
        # Narrow = under 80 % of the widest track on the path (a 0.625 mm step-down into a pad on a 1.0 mm trunk
        # is a neck too). A whole path of at most 3 mm between its two pads is one neck, whatever its widths.
        whole = sum(span(t) for t in tracks) <= 3e6
        narrow = list(tracks) if whole else [t for t in tracks if t.GetWidth() < 0.8 * widest]
        # Each narrow track is judged with the connected run of tracks no wider than itself: a 0.3 mm pin stub
        # between a pad and wider copper is its own neck, even when moderately narrow copper continues beyond
        # it (merged into one run of more than 3 mm, the stub would be rated as an endless trace). A whole path
        # of at most 3 mm stays one neck.
        groups = connected_runs(narrow) if whole else []
        if not whole:
            seen = set()
            for level in sorted({t.GetWidth() for t in narrow}):
                for g in connected_runs([t for t in narrow if t.GetWidth() <= level + 1000]):
                    if not any(abs(t.GetWidth() - level) <= 1000 for t in g['items']):
                        continue
                    key = frozenset(id(t) for t in g['items'])
                    if key not in seen:
                        seen.add(key)
                        groups.append(g)
        return whole, groups

    def _parallel_pins(self, group, pads):
        """How many pins share a neck's current: when the neck ends on a pad of the path, that part's pads
        on the same net that are not much larger than it (at most four times its area)."""
        share = 1
        for pad in pads:
            reach = max(pad.GetSize().x, pad.GetSize().y) / 2 + 1000
            at = pad.GetPosition()
            if any(math.hypot(e[0] - at.x, e[1] - at.y) <= reach for e in group['ends']):
                parent = pad.GetParentFootprint()
                if parent is not None:
                    share = max(
                        share,
                        sum(
                            1
                            for other in parent.Pads()
                            if other.GetNetCode() == pad.GetNetCode()
                            and other.GetSize().x * other.GetSize().y <= 4 * pad.GetSize().x * pad.GetSize().y
                        ),
                    )
        return share

    def path(self, a: Mapping[str, str], b: Mapping[str, str], layers: Collection[str]) -> Report:
        """Cheapest-resistance copper path from pin a to pin b (each dict(ref, pin)) using tracks on the
        named layers only: dict(status='path-bound', resistance_ohm, objects, breakdown_ohm, object_counts),
        or status 'no-explicit-path' with resistance_ohm None. The first and last object are charged their
        terminal resistance."""
        starts = self.pins.get((a['ref'], a['pin']), [])
        goals = set(self.pins.get((b['ref'], b['pin']), []))
        if not starts or not goals:
            raise ValueError('Power pin has no physical pads')
        nets = {self.items[k].GetNetCode() for k in [*starts, *goals]}
        if len(nets) != 1:
            raise ValueError('Wire power branch crosses electrical nets')
        layer_names = {l['name']: i for i, l in enumerate(self.design['layers'])}
        if not layers or any(l not in layer_names for l in layers):
            raise ValueError('Unsupported power branch layer set')
        allowed = {layer_names[l] for l in layers}
        cache_key = (tuple(sorted(starts)), tuple(sorted(goals)), tuple(sorted(allowed)))
        if cache_key in self.cache:
            return self.cache[cache_key]

        def usable(key):
            item = self.items[key]
            return (
                isinstance(item, self.pcb.PAD)
                or isinstance(item, self.pcb.PCB_VIA)
                or self.layers.get(item.GetLayer()) in allowed
            )

        distances = {k: self.terminal[k] for k in starts}
        parent = {k: None for k in starts}
        queue = [(r, k) for k, r in distances.items()]
        heapq.heapify(queue)
        while queue:
            cost, key = heapq.heappop(queue)
            if cost != distances[key]:
                continue
            if key in goals:
                path = []
                p = key
                while p is not None:
                    path.append(p)
                    p = parent[p]
                path.reverse()
                result = self._bound_path(path, cost)
                self.cache[cache_key] = result
                return result
            for neighbor in self.adjacency[key]:
                if not usable(neighbor):
                    continue
                value = (
                    cost
                    + (self.terminal[neighbor] if neighbor in goals else self.resistance[neighbor])
                    + self.neck.get((key, neighbor), 0.0)
                )
                if value < distances.get(neighbor, math.inf):
                    distances[neighbor] = value
                    parent[neighbor] = key
                    heapq.heappush(queue, (value, neighbor))
        result = dict(status='no-explicit-path', resistance_ohm=None, objects=[])
        self.cache[cache_key] = result
        return result

    def _bound_path(self, path, cost):
        """The result of `path` for a found path, with the share of each object kind in the bound."""
        kinds = [
            'via'
            if isinstance(self.items[k], self.pcb.PCB_VIA)
            else 'pad'
            if isinstance(self.items[k], self.pcb.PAD)
            else 'track'
            for k in path
        ]
        breakdown = defaultdict(float)
        for i, k in enumerate(path):
            breakdown[kinds[i]] += self.terminal[k] if i == 0 or i == len(path) - 1 else self.resistance[k]
            if i:
                breakdown['neck'] += self.neck.get((path[i - 1], k), 0.0)
        return dict(
            status='path-bound',
            resistance_ohm=cost,
            objects=path,
            breakdown_ohm={k: round(v, 6) for k, v in sorted(breakdown.items())},
            object_counts={kind: sum(found == kind for found in kinds) for kind in ('track', 'via', 'pad')},
        )


class _PathLimits:
    """Collects ampacity offers along one path: the lowest overall (best) and the lowest per object (per)."""

    def __init__(self):
        self.best = None
        self.per = {}

    def offer(self, allowed, kind, layer, external, area, at, width, members=()):
        info = dict(
            allowed_a=allowed,
            kind=kind,
            layer=layer,
            external=external,
            area_m2=area,
            x_mm=round(at[0] / 1e6, 2),
            y_mm=round(at[1] / 1e6, 2),
            size_mm=round(width / 1e6, 3),
        )
        for k in members:
            if k not in self.per or allowed < self.per[k]['allowed_a']:
                self.per[k] = info
        if self.best is None or allowed < self.best['allowed_a']:
            self.best = dict(info)

    def result(self):
        if self.best is not None:
            self.best['objects'] = self.per
        return self.best


def connected_runs(tracks: Iterable[pcbnew.PCB_TRACK]) -> list[Report]:
    """Group tracks whose end points meet (within 1 um): [dict(ends={points}, items=[tracks])]."""
    point = lambda p: (p.x, p.y)
    found = []
    for t in tracks:
        ends = {point(t.GetStart()), point(t.GetEnd())}
        hit = [
            g
            for g in found
            if any(abs(a[0] - b[0]) <= 1000 and abs(a[1] - b[1]) <= 1000 for a in ends for b in g['ends'])
        ]
        merged = dict(ends=set(ends), items=[t])
        for g in hit:
            merged['ends'] |= g['ends']
            merged['items'] += g['items']
            found.remove(g)
        found.append(merged)
    return found


class PourStrip:
    """A straight strip of filled zone copper between two same-net contacts (vias, solidly connected pads)."""

    def __init__(self, net: int, layer: int, a: tuple[int, int], b: tuple[int, int], width_nm: int) -> None:
        self.net, self.layer, self.a, self.b, self.width = net, layer, a, b, width_nm

    def GetNetCode(self) -> int:
        return self.net

    def GetLayer(self) -> int:
        return self.layer


POUR_STRIP_WIDTHS_M = (
    3e-3,
    2e-3,
    1.5e-3,
    1e-3,
    0.5e-3,
)  # straight strips tried between two pour contacts, widest first


def filled_pieces(zone: pcbnew.ZONE, layer: int) -> list[Piece]:
    """[(outline, [holes])] vertex lists in nm: the pieces of a zone's fill on one layer."""
    fill = zone.GetFilledPolysList(layer)
    chain = lambda c: [(c.CPoint(k).x, c.CPoint(k).y) for k in range(c.PointCount())]
    return [
        (chain(fill.Outline(i)), [chain(fill.Hole(i, h)) for h in range(fill.HoleCount(i))])
        for i in range(fill.OutlineCount())
    ]


def strip_inside(pieces: Iterable[Piece], a: Sequence[float], b: Sequence[float], width: float) -> bool:
    """True when the straight strip of the given width centred on segment ab lies entirely in one filled
    piece. pieces: [(outline, [holes])] vertex lists in the same unit as a, b and width. Exact for
    polygons: all corners inside the outline and outside the holes, no boundary edge meeting a strip
    edge and no hole vertex inside the strip."""
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    if length <= 0:
        return False
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    nx, ny = -uy * width / 2, ux * width / 2
    corners = [(a[0] + nx, a[1] + ny), (b[0] + nx, b[1] + ny), (b[0] - nx, b[1] - ny), (a[0] - nx, a[1] - ny)]
    edges = [(corners[i - 1], corners[i]) for i in range(4)]
    within = lambda p: (
        0 <= (p[0] - a[0]) * ux + (p[1] - a[1]) * uy <= length
        and abs((p[0] - a[0]) * uy - (p[1] - a[1]) * ux) <= width / 2
    )
    for outline, holes in pieces:
        if not all(_inside(c, outline) for c in corners) or any(_inside(c, h) for h in holes for c in corners):
            continue
        if any(
            _crosses(p, q, loop[i - 1], loop[i])
            for loop in (outline, *holes)
            for i in range(len(loop))
            for p, q in edges
        ):
            continue
        if any(within(v) for h in holes for v in h):
            continue
        return True
    return False


def pour_island_members(pieces: Iterable[Piece], contacts: Iterable[tuple[str, Sequence[float]]]) -> list[list[str]]:
    """[[contact keys] per filled piece]: a contact (key, point) belongs to the piece whose outline
    contains the point outside its holes. pieces: [(outline, [holes])] of one zone layer as filled.
    Separate pieces are separate islands; a key may appear with several points."""
    members = []
    for outline, holes in pieces:
        keys = []
        for key, at in contacts:
            if key not in keys and _inside(at, outline) and not any(_inside(at, h) for h in holes):
                keys.append(key)
        members.append(keys)
    return members


def trunk_pour_names(design: Design) -> set[str]:
    """Names of the regional pours that belong to an explicit-copper net's tree (a plane declared with trunk=True)."""
    return {p['name'] for p in design.get('planes', []) if p.get('trunk')}


def _inside(p, loop):
    """Ray-casting point-in-polygon on a vertex list."""
    x, y = p
    inside = False
    for i in range(len(loop)):
        (x1, y1), (x2, y2) = loop[i - 1], loop[i]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _crosses(a, b, c, d):
    """Segments ab and cd intersect or touch."""
    o = lambda p, q, r: (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    d1, d2, d3, d4 = o(c, d, a), o(c, d, b), o(a, b, c), o(a, b, d)
    if ((d1 > 0) != (d2 > 0) or d1 == 0 or d2 == 0) and ((d3 > 0) != (d4 > 0) or d3 == 0 or d4 == 0):
        return (
            min(a[0], b[0]) <= max(c[0], d[0])
            and min(c[0], d[0]) <= max(a[0], b[0])
            and min(a[1], b[1]) <= max(c[1], d[1])
            and min(c[1], d[1]) <= max(a[1], b[1])
        )
    return False
