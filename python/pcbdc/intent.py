# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Typed placement and routing intent, derived from what the board declares.

A netlist says what is connected; intent says why parts belong together: this capacitor decouples that supply
pin, this resistor belongs to that device, these parts form one circuit. `derive()` turns a compiled design
into three tables the engine reads (relationships, ownership, groups) and a report that explains every row.

    relationships, ownership, groups, report = derive(data, intent, board.placement_intent)

Precedence is authored > frozen > default > none. An authored row is declared in the board source; a frozen row
comes from a guidance file the board names; a default row follows from the rules below. Default rules read only
the compiled connectivity, declared reference planes, declared supply nets (power tree, power net policies,
rails), functional blocks, modules and ownership. They never read reference designators, values or footprint
names. Every relationship carries its provenance (authored:<file:line>, frozen:<asset>, default:<rule>), and an
ambiguous case produces a diagnostic instead of a guess. The numeric defaults in KINDS are starting values;
changing one needs a measured comparison like any other heuristic.

The layout checks (`cells`, `escape_rooms`) decide what can be known before any placement: how much area a
cell of parts reserves around its owner, how much room a row of pins needs to escape, and which of these
already collide with a fixed part or leave the board. They return keep-out areas for the design and findings
{id, severity, text}; a finding does not stop compilation, because the placer handles each case and reports it
again under the same name.

Parts:
  1. Kinds of relationship and their defaults
  2. derive(): the step table and the Derivation the steps share
  3. The steps, in table order
  4. Power: power_trees, branch_peaks, power_model (typed power trees for the engine)
  5. Frozen guidance: remap_frozen_pins
  6. Layout checks: cells, escape_rooms and their box geometry; proximity_bounds (distances fixed geometry decides),
     loose_relations (distance rules between two free parts, which the placer does not hold)
  7. Pin locality: localize_pins (a bounded placement correction)
"""

from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, TypeAlias

if TYPE_CHECKING:
    from pcbdc.board import PinRef, Report
    from pcbdc.engine import Candidate

Box: TypeAlias = tuple[int, int, int, int]  # (x1, y1, x2, y2) in nm
PadBox: TypeAlias = tuple[int, int, int, int, bool]  # a pad's box and whether the pad is connected

# ---- Part 1: kinds of relationship and their defaults ----

# kind: (default target distance in mm or None, default weight)
KINDS = {
    'decouples': (2.0, 1.0),
    'bulk': (8.0, 0.5),
    'power_path': (5.0, 1.0),
    'current_loop': (None, 2.0),
    'protects': (3.0, 1.0),
    'support': (4.0, 0.5),
    'terminates': (2.0, 1.0),
    'timing': (3.0, 1.0),
    'signal_path': (None, 2.0),
    'bank': (6.0, 0.4),
}
# With the engine option passive_levers (the same switch as the native placement levers): decoupling pulls from
# zero distance and support from 1 mm, with heavier weights, so that module cohesion cannot clump passives away
# from their pins.
LEVER_KINDS = {'decouples': (None, 6.0), 'bulk': (4.0, 0.5), 'support': (1.0, 2.0), 'terminates': (1.0, 1.0)}
GROUP_KINDS = ('circuit', 'bank', 'array', 'rigid', 'module', 'functional')
DOMAIN_KINDS = ('analog', 'noisy', 'quiet')
# Frozen guidance categories mapped onto typed placement kinds.
FROZEN_CATEGORIES = {
    'local-bypass': 'decouples',
    'bulk-bank': 'bulk',
    'power-path': 'power_path',
    'interface-protection': 'protects',
    'protection-proximity': 'protects',
    'current-limit': 'support',
    'local-support': 'support',
    'timing': 'timing',
    'signal-path': 'signal_path',
    'source-termination': 'terminates',
    'device-group': 'bank',
}
# Roles that exclude each other on one part: an authored or frozen member of a
# family suppresses defaults of the whole family.
FAMILY = {'decouples': 'shunt', 'bulk': 'shunt', 'protects': 'local', 'support': 'local'}
# Ownership search stays local: a passive reaches its owner through at most this
# many other passives (e.g. RC filter: capacitor -> resistor -> device pin).
OWNERSHIP_HOPS = 2


def endpoint(component: int, pads: Iterable[int]) -> Report:
    """One side of a relationship: a component index and the indices of its pads that take part."""
    return dict(component=component, pads=sorted(set(pads)))


def relationship(
    kind: str,
    a: Report,
    b: Report | None,
    provenance: str,
    rule: str,
    reason: str,
    target_mm: float | None = None,
    weight: float | None = None,
    scale: float = 1.0,
) -> Report:
    """A relationship row. Target distance and weight default to the kind's entry in KINDS."""
    from pcbdc import engine

    target, base = (LEVER_KINDS.get(kind) if engine.options.enabled('passive_levers') else None) or KINDS[kind]
    target = target if target_mm is None else target_mm
    return dict(
        kind=kind,
        a=a,
        b=b,
        target_nm=-1 if target is None else round(target * 1e6),
        weight=float((base if weight is None else weight) * scale),
        provenance=provenance,
        rule=rule,
        reason=reason,
    )


# ---- Part 2: derive(), its step table and the Derivation ----


def derive(data: dict, intent: dict, authored: dict) -> tuple[list, list, list, dict]:
    """Return (relationships, ownership, groups, report) for a compiled design dict.

    intent is the board's intent record (frozen guidance, net roles, power tree); authored is
    board.placement_intent (relationships, ownership, groups, rails and connectors declared in the source)."""
    d = Derivation(data=data, intent=intent, authored=authored)
    for step in steps():
        step(d)
    return d.relationships, [dict(member=c, **row) for c, row in sorted(d.ownership.items())], d.groups, d.report


def steps() -> list[Callable[['Derivation'], None]]:
    """The whole derivation, in order. Each row is a function in Part 3."""
    return [
        index_connectivity,  # which pads and nets each component has
        read_roles,  # reference nets, net roles, pin roles
        find_supply_nets,  # from the power tree, net policies and declared rails
        find_shunts,  # two-net parts with one side on a reference net
        add_authored,  # relationships and ownership declared in the board source
        add_frozen,  # relationships and ownership from frozen guidance files
        default_ownership,  # a passive belongs to the one device its local nets reach
        default_decoupling,  # a reference shunt on a supply net decouples a device pin
        default_protection,  # a part whose local nets all reach one connector protects it
        default_support,  # a part sharing a local net with a device supports it
        default_power_paths,  # copper branches of the declared power tree
        form_groups,  # functional blocks, owner circuits, bulk banks, authored groups
        write_report,  # counts by kind, provenance and rule; diagnostics
    ]


@dataclass
class Derivation:
    """What the steps share: the compiled design, connectivity tables, and the results as they grow."""

    data: dict
    intent: dict
    authored: dict

    # Connectivity (index_connectivity). Components, pads and nets are named by their index in the design.
    components: list = field(default_factory=list)
    pads: list = field(default_factory=list)
    nets: list = field(default_factory=list)
    ci: dict = field(default_factory=dict)  # reference -> component
    pad_index: Any = None  # component -> pad number -> pads
    comp_nets: Any = None  # component -> net -> its pads on that net
    net_comps: Any = None  # net -> components

    # What the board says about nets and pins (read_roles, find_supply_nets, find_shunts).
    reference: dict = field(default_factory=dict)  # net -> why it is a reference net
    supply: dict = field(default_factory=dict)  # net -> why it is a supply net
    roles: dict = field(default_factory=dict)  # net name -> 'signal' or 'power'
    pad_role: dict = field(default_factory=dict)  # pad -> authored pin role, or None
    tree_item: Any = None  # the frozen input that holds the power tree
    tree: Any = None  # the power tree itself
    devices: set = field(default_factory=set)  # components on three or more nets
    shunts: dict = field(default_factory=dict)  # two-net component with one reference net -> its other net
    connectors: set = field(default_factory=set)  # default_ownership

    # Results.
    relationships: list = field(default_factory=list)
    covered: Any = field(default_factory=lambda: defaultdict(set))  # (component, family) -> provenances present
    ownership: dict = field(default_factory=dict)  # member -> {owner, provenance}
    groups: list = field(default_factory=list)
    diagnostics: list = field(default_factory=list)
    report: dict = field(default_factory=dict)

    def pins(self, ref: str, numbers: Iterable[str] | None = None, context: str = '') -> Report:
        """Endpoint for the named pins of a component (all its pads when numbers is None)."""
        ci, pad_index = self.ci, self.pad_index
        if ref not in ci:
            raise ValueError('Unknown component in relationship: ' + ref + context)
        c = ci[ref]
        if numbers is None:
            return endpoint(c, [i for group in pad_index[c].values() for i in group])
        found = []
        for n in numbers:
            if n not in pad_index[c]:
                raise ValueError('Unknown pin %s.%s%s' % (ref, n, context))
            found += pad_index[c][n]
        return endpoint(c, found)

    def supply_pins(self, owner: int, net: int) -> list[int]:
        """The owner's pads on a supply net: its power_in pins when the board types them, else all."""
        all_pads = self.comp_nets[owner][net]
        typed = [p for p in all_pads if self.pad_role.get(p) == 'power_in']
        return typed or all_pads

    def local(self, net: int) -> bool:
        """A net that is neither supply nor reference."""
        return net not in self.supply and net not in self.reference

    def add(self, rel: Report) -> None:
        self.relationships.append(rel)
        self.covered[(rel['a']['component'], FAMILY.get(rel['kind'], rel['kind']))].add(
            rel['provenance'].split(':', 1)[0]
        )

    def default(self, rel: Report) -> None:
        """Add a default relationship unless the part already has intent that outranks it."""
        prior = self.covered.get((rel['a']['component'], FAMILY.get(rel['kind'], rel['kind'])), set())
        # One role per family on a part (first default wins); other kinds yield
        # only to authored or frozen intent.
        if 'authored' in prior or 'frozen' in prior or (prior and rel['kind'] in FAMILY):
            return
        self.add(rel)


# ---- Part 3: the steps, in table order ----


def index_connectivity(d: Derivation) -> None:
    """Reads the design's components, pads and nets; adds the lookup tables ci, pad_index, comp_nets, net_comps."""
    d.components, d.pads, d.nets = d.data['components'], d.data['pads'], d.data['nets']
    components, pads = d.components, d.pads
    d.ci = {c['reference']: i for i, c in enumerate(components)}
    d.pad_index = pad_index = defaultdict(dict)
    for i, p in enumerate(pads):
        pad_index[p['component']].setdefault(p['number'], []).append(i)
    d.comp_nets = comp_nets = defaultdict(lambda: defaultdict(list))
    d.net_comps = net_comps = defaultdict(set)
    for i, p in enumerate(pads):
        if p.get('net', -1) >= 0:
            comp_nets[p['component']][p['net']].append(i)
            net_comps[p['net']].add(p['component'])


def read_roles(d: Derivation) -> None:
    """Reads the planes, the routing net roles and the pin roles in component metadata; adds d.reference,
    d.roles and d.pad_role."""
    components, pads = d.components, d.pads
    d.reference = {p['net']: 'declared-plane' for p in d.data['planes']}
    d.roles = {
        n: ('signal' if r in ('diff_pair', 'clock', 'analog') else r)
        for n, r in d.intent.get('routing_net_roles', {}).items()
    }
    # Pin roles from the board source (Pin(role=...)); power_in pins bind
    # decoupling to the specific supply pin instead of every pad on the rail.
    pin_roles = {}
    for c_index, c in enumerate(components):
        try:
            meta = json.loads(c.get('metadata_json') or '{}')
        except ValueError:
            meta = {}
        for number, pin in (meta.get('pins') or {}).items():
            role = (pin or {}).get('role')
            if role and role != 'passive':
                pin_roles[(c_index, str((pin or {}).get('number', number)))] = role
    d.pad_role = {i: pin_roles.get((p['component'], p['number'])) for i, p in enumerate(pads)}


def find_supply_nets(d: Derivation) -> None:
    """Reads the power tree, the net policies (role, priority, preferred width) and the declared rails; adds
    d.supply with the reason for each net, and d.tree."""
    components, pads, nets = d.components, d.pads, d.nets
    reference, supply, roles = d.reference, d.supply, d.roles
    d.tree_item, d.tree = power_trees(d.intent)
    tree = d.tree
    if tree:
        pad_net = {(components[p['component']]['reference'], p['number']): p['net'] for p in pads}
        for forest in tree['trees'].values():
            for node in forest['nodes']:
                net = pad_net.get((node['pin']['ref'], node['pin']['pin']), -1)
                if net >= 0 and net not in reference:
                    supply.setdefault(net, 'declared-power-tree')
    for i, n in enumerate(nets):
        if (
            i not in reference
            and roles.get(n['name']) != 'signal'
            and (roles.get(n['name']) == 'power' or n['priority'] > 0 or n['preferred_width_nm'] > n['width_nm'])
        ):
            supply.setdefault(i, 'declared-net-policy')
    for name in d.authored.get('rails', []):
        supply.setdefault(next(i for i, n in enumerate(nets) if n['name'] == name), 'declared-rail')


def find_shunts(d: Derivation) -> None:
    """Reads the connectivity; adds d.devices (parts on three or more nets) and d.shunts (two-net parts with
    one side on a reference net). A net with two or more shunts and three or more devices is taken as a
    supply net even when nothing declares it."""
    components, nets, comp_nets, net_comps = d.components, d.nets, d.comp_nets, d.net_comps
    reference, supply, roles = d.reference, d.supply, d.roles
    d.devices = devices = {c for c in range(len(components)) if len(comp_nets[c]) >= 3}
    two_net = {c for c in range(len(components)) if len(comp_nets[c]) == 2}
    d.shunts = shunts = {
        c: next(n for n in comp_nets[c] if n not in reference)
        for c in two_net
        if sum(n in reference for n in comp_nets[c]) == 1
    }
    shunt_count = defaultdict(int)
    for net in shunts.values():
        shunt_count[net] += 1
    for net, count in shunt_count.items():
        hub = len(net_comps[net] & devices)
        if net not in supply and roles.get(nets[net]['name']) != 'signal' and count >= 2 and hub >= 3:
            supply[net] = 'default:supply-structure (>=2 reference shunts, >=3 devices)'


def add_authored(d: Derivation) -> None:
    """Reads the relationships and ownership declared in the board source; adds them first, so that frozen
    and default rows yield to them."""
    ci, authored, ownership = d.ci, d.authored, d.ownership
    for item in authored.get('relationships', []):
        a = d.pins(item['a'][0], item['a'][1])
        b = d.pins(item['b'][0], item['b'][1]) if item.get('b') else None
        d.add(
            relationship(
                item['kind'],
                a,
                b,
                'authored:' + item['source'],
                'authored',
                item['reason'],
                item.get('target_mm'),
                item.get('weight'),
            )
        )
    for owner, members, source in authored.get('ownership', []):
        for ref in members:
            ownership[ci[ref]] = dict(owner=ci[owner], provenance='authored:' + source)


def add_frozen(d: Derivation) -> None:
    """Reads the placement guidance of each frozen input (adjacency rows and belongs_to); adds a relationship
    per row whose category maps onto a kind, and ownership where none is authored. Rows that name unknown
    parts or categories become diagnostics."""
    ci, covered, ownership, diagnostics = d.ci, d.covered, d.ownership, d.diagnostics
    for item in d.intent.get('frozen_inputs', []):
        guidance = item.get('value', {}).get('placement')
        if not guidance:
            continue
        origin = 'frozen:' + item['declaration']['path']
        for entry in guidance.get('adjacency', []):
            if entry['a']['ref'] not in ci or entry['b']['ref'] not in ci:
                diagnostics.append(
                    dict(kind='frozen-entry-unknown-part', source=origin, parts=[entry['a']['ref'], entry['b']['ref']])
                )
                continue
            kind = FROZEN_CATEGORIES.get(entry.get('category'))
            if kind is None:
                diagnostics.append(dict(kind='unmapped-frozen-category', category=entry.get('category'), source=origin))
                continue
            if 'authored' in covered.get((ci[entry['a']['ref']], FAMILY.get(kind, kind)), ()):
                continue
            d.add(
                relationship(
                    kind,
                    d.pins(entry['a']['ref'], entry['a'].get('pins')),
                    d.pins(entry['b']['ref'], entry['b'].get('pins')),
                    origin,
                    'category:' + entry['category'],
                    entry.get('reason', ''),
                    entry.get('target_mm'),
                    entry.get('weight'),
                )
            )
        for ref, owner in guidance.get('belongs_to', {}).items():
            if ref in ci and owner in ci and ci[ref] not in ownership:
                ownership[ci[ref]] = dict(owner=ci[owner], provenance=origin)


def default_ownership(d: Derivation) -> None:
    """Default ownership: a non-device reaches exactly one device through local (non-supply, non-reference)
    nets within OWNERSHIP_HOPS passives. Reaching several devices is a diagnostic, not a guess.

    Reads the connectivity and the declared connectors; adds to d.ownership and sets d.connectors."""
    components, comp_nets, net_comps = d.components, d.comp_nets, d.net_comps
    devices, ownership, diagnostics = d.devices, d.ownership, d.diagnostics
    d.connectors = connectors = {d.ci[r] for r in d.authored.get('connectors', [])}
    for c in range(len(components)):
        if c in devices or c in ownership or c in connectors:
            continue
        frontier, seen, found = {c}, {c}, set()
        for _ in range(OWNERSHIP_HOPS + 1):
            following = set()
            for part in frontier:
                for net in comp_nets[part]:
                    if not d.local(net):
                        continue
                    for other in net_comps[net] - seen:
                        (found if other in devices else following).add(other)
            seen |= following
            frontier = following
            if found:
                break
        if len(found) == 1:
            ownership[c] = dict(owner=next(iter(found)), provenance='default:ownership-local-nets')
        elif len(found) > 1:
            diagnostics.append(
                dict(
                    kind='ambiguous-ownership',
                    component=components[c]['reference'],
                    candidates=sorted(components[device]['reference'] for device in found),
                )
            )


def default_decoupling(d: Derivation) -> None:
    """Decoupling: a reference shunt on a supply net decouples its owner's supply pin; else the only device on
    that supply in its module; else the nearest device supply pin on the net.

    Reads d.shunts, d.supply and d.ownership; adds 'decouples' relationships, or a diagnostic for a shunt on
    a supply no device uses."""
    components, nets, comp_nets = d.components, d.nets, d.comp_nets
    devices, supply, ownership = d.devices, d.supply, d.ownership
    for c, net in sorted(d.shunts.items()):
        if net not in supply:
            continue
        a = endpoint(c, comp_nets[c][net])
        owner = ownership.get(c, {}).get('owner')
        if owner is not None and net in comp_nets[owner]:
            d.default(
                relationship(
                    'decouples',
                    a,
                    endpoint(owner, d.supply_pins(owner, net)),
                    'default:decouples-owner',
                    'decouples-owner',
                    'Reference shunt on a supply pin of its owner',
                )
            )
            continue
        module = components[c]['module']
        same = [device for device in devices if components[device]['module'] == module and net in comp_nets[device]]
        if len(same) == 1:
            d.default(
                relationship(
                    'decouples',
                    a,
                    endpoint(same[0], d.supply_pins(same[0], net)),
                    'default:decouples-module',
                    'decouples-module',
                    'Only device on this supply within the authored module',
                )
            )
            continue
        targets = [p for device in sorted(devices) if net in comp_nets[device] for p in comp_nets[device][net]]
        if targets:
            # Pin set with nearest-pin semantics in the evaluator.
            d.default(
                relationship(
                    'decouples',
                    a,
                    dict(component=-1, pads=sorted(targets)),
                    'default:decouples-nearest',
                    'decouples-nearest',
                    'Nearest device supply pin on this net',
                )
            )
        else:
            d.diagnostics.append(
                dict(kind='shunt-without-device', component=components[c]['reference'], net=nets[net]['name'])
            )


def default_protection(d: Derivation) -> None:
    """Protection: every local net of a part reaches the same declared connector.

    Reads the connectivity and d.connectors; adds 'protects' relationships."""
    components, comp_nets, net_comps, connectors = d.components, d.comp_nets, d.net_comps, d.connectors
    for c in range(len(components)):
        if c in connectors:
            continue
        nets_local = [n for n in comp_nets[c] if d.local(n)]
        hosts = [net_comps[n] & connectors for n in nets_local]
        if nets_local and all(len(h) == 1 for h in hosts) and len(set().union(*hosts)) == 1:
            host = next(iter(hosts[0]))
            d.default(
                relationship(
                    'protects',
                    endpoint(c, [p for n in nets_local for p in comp_nets[c][n]]),
                    endpoint(host, [p for n in nets_local for p in comp_nets[host][n]]),
                    'default:protects-connector',
                    'protects-connector',
                    'All local nets reach one declared connector',
                )
            )


def default_support(d: Derivation) -> None:
    """Support: a non-device part with a local net that touches devices supports its owner when the owner is
    among them, else the nearest device pin on those nets (at half weight).

    Reads the connectivity, d.shunts and d.ownership; adds 'support' relationships."""
    components, comp_nets, net_comps = d.components, d.comp_nets, d.net_comps
    devices, connectors, shunts, supply, ownership = d.devices, d.connectors, d.shunts, d.supply, d.ownership
    for c in range(len(components)):
        if c in devices or c in connectors or c in shunts and shunts[c] in supply:
            continue
        nets_local = [n for n in comp_nets[c] if d.local(n)]
        if not nets_local:
            continue
        a = endpoint(c, [p for n in nets_local for p in comp_nets[c][n]])
        owner = ownership.get(c, {}).get('owner')
        touching = sorted({device for n in nets_local for device in net_comps[n] & devices})
        if owner is not None and owner in touching:
            target = endpoint(owner, [p for n in nets_local if n in comp_nets[owner] for p in comp_nets[owner][n]])
            d.default(
                relationship(
                    'support', a, target, 'default:support-owner', 'support-owner', 'Local net shared with its owner'
                )
            )
        elif touching:
            targets = [
                p for device in touching for n in nets_local if n in comp_nets[device] for p in comp_nets[device][n]
            ]
            d.default(
                relationship(
                    'support',
                    a,
                    dict(component=-1, pads=sorted(targets)),
                    'default:support-nearest',
                    'support-nearest',
                    'Nearest device pin on its local nets',
                    scale=0.5,
                )
            )


def default_power_paths(d: Derivation) -> None:
    """Power path: copper branches of the declared power tree between different parts, weighted by the
    square of the branch's peak current.

    Reads d.tree; adds 'power_path' relationships."""
    tree = d.tree
    if tree:
        peaks = branch_peaks(tree)
        seen_pairs = set()
        for forest in tree['trees'].values():
            nodes = {n['id']: n for n in forest['nodes']}
            for b in forest['branches']:
                if b.get('kind') == 'converter':
                    continue
                u, v = nodes[b['from']]['pin'], nodes[b['to']]['pin']
                if u['ref'] == v['ref'] or (u['ref'], u['pin'], v['ref'], v['pin']) in seen_pairs:
                    continue
                seen_pairs.add((u['ref'], u['pin'], v['ref'], v['pin']))
                d.default(
                    relationship(
                        'power_path',
                        d.pins(u['ref'], [u['pin']]),
                        d.pins(v['ref'], [v['pin']]),
                        'default:power-path-tree',
                        'power-path-tree',
                        'Declared power-tree copper branch %s' % b['id'],
                        scale=max(1.0, peaks.get(b['id'], 0) ** 2),
                    )
                )


def form_groups(d: Derivation) -> None:
    """Groups: functional blocks, owner circuits, banks; modules stay weak.

    Reads the design's functional groups, d.ownership, the bulk relationships and the authored groups; adds
    d.groups."""
    components, ci, groups = d.components, d.ci, d.groups
    for g in d.data.get('functional_groups', []):
        kind = 'circuit' if g['source'] == 'functional_block' else 'module'
        groups.append(
            dict(
                name=g['name'],
                kind=kind,
                components=g['components'],
                provenance='authored:functional_block' if kind == 'circuit' else 'authored:module',
            )
        )
    owned = defaultdict(list)
    for c, row in d.ownership.items():
        owned[row['owner']].append(c)
    for owner, members in sorted(owned.items()):
        groups.append(
            dict(
                name='owner/' + components[owner]['reference'],
                kind='circuit',
                components=sorted([owner] + members),
                provenance='default:owner-circuit',
            )
        )
    banks = defaultdict(list)
    for rel in d.relationships:
        if rel['kind'] == 'bulk':
            banks[tuple(rel['b']['pads'])].append(rel['a']['component'])
    for key, members in banks.items():
        if len(set(members)) >= 3:
            groups.append(
                dict(
                    name='bank/' + components[members[0]]['reference'],
                    kind='bank',
                    components=sorted(set(members)),
                    provenance='default:bank-bulk',
                )
            )
    for name, refs, kind, source in d.authored.get('groups', []):
        groups.append(
            dict(name=name, kind=kind, components=sorted(ci[r] for r in refs), provenance='authored:' + source)
        )


def write_report(d: Derivation) -> None:
    """Reads every result; adds d.report: counts by kind, provenance and rule, the parts that have nothing but
    connectivity, the supply and reference nets with their reasons, and the diagnostics."""
    components, nets, relationships, ownership, groups = d.components, d.nets, d.relationships, d.ownership, d.groups
    supply, reference, tree, tree_item = d.supply, d.reference, d.tree, d.tree_item
    rank = {'authored': 3, 'frozen': 2, 'default': 1}
    level = {}
    for rel in relationships:
        for side in (rel['a'], rel['b']):
            if side and side['component'] >= 0:
                kind = rel['provenance'].split(':', 1)[0]
                if rank[kind] > rank.get(level.get(side['component']), 0):
                    level[side['component']] = kind
    for c, row in ownership.items():
        kind = row['provenance'].split(':', 1)[0]
        if rank[kind] > rank.get(level.get(c), 0):
            level[c] = kind
    classes = {components[c]['reference']: level.get(c, 'connectivity-only') for c in range(len(components))}
    loads_without = []
    if tree:
        for forest_name, forest in tree['trees'].items():
            for node in forest['nodes']:
                if node['kind'] == 'load' and not node.get('loads'):
                    loads_without.append(forest_name + '/' + node['id'])
    tree_nets = {n for n, why in supply.items() if why == 'declared-power-tree'}
    d.report = dict(
        relationships=dict(
            total=len(relationships),
            by_kind=_count(r['kind'] for r in relationships),
            by_provenance=_count(r['provenance'].split(':', 1)[0] for r in relationships),
            by_rule=_count(r['rule'] for r in relationships),
        ),
        ownership=dict(
            total=len(ownership), by_provenance=_count(r['provenance'].split(':', 1)[0] for r in ownership.values())
        ),
        groups=_count(g['kind'] for g in groups),
        parts=dict(
            total=len(components),
            by_class=_count(classes.values()),
            connectivity_only=sorted(r for r, k in classes.items() if k == 'connectivity-only'),
        ),
        supply_nets={nets[n]['name']: why for n, why in sorted(supply.items())},
        reference_nets={nets[n]['name']: why for n, why in sorted(reference.items())},
        unannotated_power_nets=sorted(
            nets[n]['name'] for n, why in supply.items() if why == 'declared-net-policy' and n not in tree_nets
        ),
        loads_without_currents=loads_without,
        no_default_rule=['current_loop', 'terminates', 'timing', 'signal_path', 'array', 'rigid', 'domain'],
        diagnostics=d.diagnostics,
        power_tree=tree_item['declaration']['path'] if tree_item else None,
    )


def _count(values):
    counts = defaultdict(int)
    for v in values:
        counts[v] += 1
    return dict(sorted(counts.items()))


# ---- Part 4: power ----


def power_trees(intent: Mapping[str, Any]) -> tuple[Report | None, Report | None]:
    """(frozen input, power tree) of the first frozen input that carries a power tree, else (None, None)."""
    for item in intent.get('frozen_inputs', []):
        tree = item.get('value', {}).get('routing', {}).get('power_tree')
        if tree:
            return item, tree
    return None, None


def branch_peaks(tree: Mapping[str, Any]) -> defaultdict[str, float]:
    """Peak current (A) through each copper branch, maxed over trees and modes.
    Converter edges scale by output/input voltage and efficiency."""
    peaks = defaultdict(float)
    for forest in tree.get('trees', {}).values():
        nodes = {n['id']: n for n in forest['nodes']}
        children = defaultdict(list)
        for b in forest['branches']:
            children[b['from']].append(b)
        for mode in forest['modes']:
            memo = {}

            def demand(key):
                if key in memo:
                    return memo[key]
                load = nodes[key].get('loads', {}).get(mode, {})
                total = max(load.get('peak_a', 0), load.get('continuous_a', 0))
                for b in children[key]:
                    value = demand(b['to'])
                    if b.get('kind') == 'converter':
                        value *= b['output_v'] / (b['input_v'] * b.get('efficiency', 1))
                    else:
                        peaks[b['id']] = max(peaks[b['id']], value, b.get('current_envelope_a', 0))
                    total += value
                memo[key] = total
                return total

            for key in nodes:
                demand(key)
    return peaks


def power_model(data: dict, intent: dict) -> list:
    """Typed power trees for native planning: parent-first nodes, the peak current
    through each node's incoming copper branch (max over modes), converter flags
    and each node's resolved drop tolerance (first matching load_tolerance: pin,
    net, or loads_at_v for load nodes). Converters that change voltage restart
    the drop; equal-voltage converters (switches, ORing) propagate it."""
    _, tree = power_trees(intent)
    if not tree:
        return []
    components, pads, nets = data['components'], data['pads'], data['nets']
    pad_of = {}
    for i, p in enumerate(pads):
        pad_of.setdefault((components[p['component']]['reference'], p['number']), i)
    tolerances = intent.get('load_tolerances', [])
    result = []
    for name, forest in sorted(tree['trees'].items()):
        nodes = {n['id']: n for n in forest['nodes']}
        incoming = {b['to']: b for b in forest['branches']}
        peak = node_peaks(forest, nodes)
        order = parent_first(nodes, incoming)
        index = {k: i for i, k in enumerate(order)}
        voltage, rows = {}, []
        for key in order:
            node, branch = nodes[key], incoming.get(key)
            if branch is None:
                voltage[key] = forest.get('nominal_v', 5)
            elif branch.get('kind') == 'converter':
                voltage[key] = branch['output_v']
            else:
                voltage[key] = voltage[branch['from']]
            pad = pad_of[(node['pin']['ref'], node['pin']['pin'])]
            net = nets[pads[pad]['net']]['name'] if pads[pad].get('net', -1) >= 0 else None
            limit = drop_limit(tolerances, name, node, net, voltage[key])
            converter = bool(branch and branch.get('kind') == 'converter')
            current = peak[key] if branch is None or converter else max(peak[key], branch.get('current_envelope_a', 0))
            rows.append(
                dict(
                    pad=pad,
                    parent=index[branch['from']] if branch else -1,
                    peak_a=float(current),
                    converter=converter,
                    voltage_change=bool(converter and branch['input_v'] != branch['output_v']),
                    limit_v=limit,
                )
            )
        env = forest.get('environment', {})
        result.append(
            dict(name=name, ambient_c=float(env.get('ambient_c', 20)), max_c=float(env.get('max_c', 20)), nodes=rows)
        )
    return result


def node_peaks(forest: Mapping[str, Any], nodes: Mapping[str, Report]) -> dict[str, float]:
    """Peak current (A) drawn through each node of one tree, maxed over its modes."""
    children = defaultdict(list)
    for b in forest['branches']:
        children[b['from']].append(b)
    peak = defaultdict(float)
    for mode in forest['modes']:
        memo = {}

        def demand(key):
            if key not in memo:
                load = nodes[key].get('loads', {}).get(mode, {})
                total = max(load.get('peak_a', 0), load.get('continuous_a', 0))
                for b in children[key]:
                    value = demand(b['to'])
                    if b.get('kind') == 'converter':
                        value *= b['output_v'] / (b['input_v'] * b.get('efficiency', 1))
                    total += value
                memo[key] = total
            return memo[key]

        for key in nodes:
            peak[key] = max(peak[key], demand(key))
    return peak


def parent_first(nodes: Mapping[str, Report], incoming: Mapping[str, Report]) -> list[str]:
    """The node ids of one tree, every node after its parent."""
    order, seen = [], set()

    def visit(key):
        if key in seen:
            return
        if key in incoming:
            visit(incoming[key]['from'])
        seen.add(key)
        order.append(key)

    for key in nodes:
        visit(key)
    return order


def drop_limit(
    tolerances: Iterable[Mapping[str, Any]], tree_name: str, node: Mapping[str, Any], net: str | None, voltage: float
) -> float:
    """Allowed voltage drop at a node: the first load tolerance that matches its pin, its net or (for a load)
    its voltage; -1.0 when none does."""
    limit = -1.0
    for t in tolerances:
        if t.get('sources') is not None and tree_name not in t['sources']:
            continue
        if (
            t.get('pin') == node['pin']['ref'] + '.' + node['pin']['pin']
            or (t.get('net') is not None and t['net'] == net)
            or (t.get('loads_at_v') == voltage and node['kind'] == 'load')
        ):
            limit = float(t['max_drop_v'])
            break
    return limit


# ---- Part 5: frozen guidance ----


def remap_frozen_pins(value: Any, pin_map: Mapping[PinRef, PinRef]) -> Any:
    """Rename pins in a frozen guidance value when a part moved to another package, so that one shared power
    blueprint serves both.

    The file's bytes and hash stay authoritative; the declaration records the
    transform. Rewrite complete pin endpoints and compound branch IDs only.
    Map simultaneously so swaps/chains never cascade into a second rename.
    """
    pattern = re.compile(
        r'(?<![A-Za-z0-9_.])(?:'
        + '|'.join(re.escape(p) for p in sorted(pin_map, key=len, reverse=True))
        + r')(?![A-Za-z0-9_.])'
    )

    def visit(item):
        if isinstance(item, str):
            return pattern.sub(lambda match: pin_map[match[0]], item)
        if isinstance(item, list):
            return [visit(x) for x in item]
        if isinstance(item, dict):
            if isinstance(item.get('ref'), str) and isinstance(item.get('pin'), str):
                endpoint = item['ref'] + '.' + item['pin']
                if endpoint in pin_map:
                    ref, pin = pin_map[endpoint].rsplit('.', 1)
                    return dict({k: visit(v) for k, v in item.items()}, ref=ref, pin=pin)
            return {k: visit(v) for k, v in item.items()}
        return item

    return visit(value)


# ---- Part 6: layout checks ----
#
# Compile-time geometry of placement cells and pin escape room: the extent of a cell in its owner's frame (so
# its area need not be drawn by hand), slots that collide inside a cell, cell copper outside the cell's
# reserved area, and the cell or escape room of a fixed part meeting another fixed part or leaving the board.
# Courtyards are taken as their bounding boxes, which is exact for rectangular courtyards at right angles; a
# part at another angle is not checked. Boxes are (x1, y1, x2, y2) in nanometres.

ESCAPE_MIN_NM, ESCAPE_MAX_NM = 500_000, 2_000_000


def cells(
    declared: Iterable[Mapping[str, Any]],
    components: Sequence[Report],
    pads: Sequence[Report],
    exclusions: Iterable[Mapping[str, Any]],
    rules: Mapping[str, Any],
    outline: Mapping[str, Any],
    allowed_overlaps: Iterable[tuple[str, str]] = (),
) -> tuple[list[Report], list[Report]]:
    """(area exclusions for cells declared with area='auto', findings)."""
    index = {c['reference']: c for c in components}
    number = {c['reference']: i for i, c in enumerate(components)}
    allowed = {frozenset((a, b)) for a, b in allowed_overlaps}
    margin = rules['clearance_nm']
    board = _box([(v['x'], v['y']) for v in outline['vertices']])
    areas, findings = [], []
    reserved = {}  # owner -> boxes of its cell areas and anchored component exclusions, owner frame
    for item in exclusions:
        if item['kind'] == 'component' and item['anchor'] >= 0:
            reserved.setdefault(components[item['anchor']]['reference'], []).append(
                _box([(v['x'], v['y']) for v in item['polygon']['vertices']])
            )
    for cell in declared:
        owner = cell['owner']
        if cell.get('area') == 'auto':
            area, lanes = cell_extent(cell, index, pads, margin)
            for k, (x1, y1, x2, y2) in enumerate([area] + lanes):
                what = 'area' if not k else 'copper lane'
                areas.append(
                    dict(
                        kind='component',
                        anchor=number[owner],
                        polygon=dict(vertices=[dict(x=x1, y=y1), dict(x=x2, y=y1), dict(x=x2, y=y2), dict(x=x1, y=y2)]),
                        layer_mask=0,
                        side='B' if index[owner]['pose']['bottom'] else 'F',
                        reason=f'cell: {what} of the {owner} cell (derived from its parts and copper)',
                        height_nm=-1,
                    )
                )
                reserved.setdefault(owner, []).append((x1, y1, x2, y2))
        # Inside the cell: every body at its slot.
        bodies = {owner: body(index[owner], pads)}
        for ref, (dx, dy, rot) in cell['slots'].items():
            bodies[ref] = placed(body(index[ref], pads), dx, dy, rot)
        findings += slot_overlaps(owner, bodies, allowed)
        findings += refused_by_own_keepouts(owner, bodies, exclusions, number)
        # Copper that belongs to a cell that can move lies in what the cell reserves (area and lanes).
        pose = fixed_pose(index[owner])
        if index[owner]['domain']['kind'] != 'Fixed' and reserved.get(owner):
            findings += stray_copper(cell, reserved[owner] + list(bodies.values()), margin)
        # A fixed owner: its cell meets the rest of the fixed board.
        if pose is None:
            continue
        findings += fixed_cell_findings(cell, pose, bodies, index, components, pads, board, allowed)
    return areas, findings


def refused_by_own_keepouts(
    owner: str, bodies: Mapping[str, Box], exclusions: Iterable[Mapping[str, Any]], number: Mapping[str, int]
) -> list[Report]:
    """Findings for members that meet a part keep-out anchored to their own owner which the placer does not open
    to the owner's parts (one declared with board.exclude(..., anchor=owner)): it refuses the member its slot.
    The cell's own area and copper lanes ('cell: ...') and escape room are open to them."""
    findings = []
    for item in exclusions:
        reason = item.get('reason') or ''
        if item['kind'] != 'component' or item['anchor'] != number[owner] or reason.startswith(('cell:', 'escape:')):
            continue
        keep = _box([(v['x'], v['y']) for v in item['polygon']['vertices']])
        for ref, box in bodies.items():
            if ref == owner or not _meet(box, keep):
                continue
            depth = min(box[2] - keep[0], keep[2] - box[0], box[3] - keep[1], keep[3] - box[1]) / 1e6
            findings.append(
                dict(
                    id=f'cell:{owner}',
                    severity='warning',
                    text=f'{ref} at its slot in the {owner} cell lies {depth:.2f} mm inside the keep-out '
                    f'"{reason}" anchored to {owner}: the placer refuses it that slot (an exclusion closed to the '
                    "owner's own parts); declare it as the cell's keepouts= to open it to the members, or move it",
                )
            )
    return findings


def slot_overlaps(owner: str, bodies: Mapping[str, Box], allowed: Collection[frozenset[str]]) -> list[Report]:
    """Findings for bodies that overlap at their slots inside one cell."""
    findings = []
    names = list(bodies)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            if _meet(bodies[a], bodies[b]) and frozenset((a, b)) not in allowed:
                findings.append(
                    dict(
                        id=f'cell:{owner}',
                        severity='error',
                        text=f'{a} and {b} overlap at their slots in the {owner} cell',
                    )
                )
    return findings


def stray_copper(cell: Mapping[str, Any], cover: Sequence[Box], margin: int) -> list[Report]:
    """Findings for tracks and vias of a movable cell that lie outside the boxes the cell reserves."""
    owner = cell['owner']
    findings = []
    for kind, pieces in copper_pieces(cell):
        out = [box for box in pieces if not any(_inside(box, r, slack=margin) for r in cover)]
        if out:
            x1, y1, x2, y2 = _union(out)
            findings.append(
                dict(
                    id=f'cell:{owner}',
                    severity='warning',
                    text=f'{kind} of the {owner} cell at ({x1 / 1e6:.2f}, {y1 / 1e6:.2f})-({x2 / 1e6:.2f}, {y2 / 1e6:.2f}) mm in its '
                    f'frame is outside the area and lanes the cell reserves: another part may block it',
                )
            )
    return findings


def fixed_cell_findings(
    cell: Mapping[str, Any],
    pose: tuple[int, int, float],
    bodies: Mapping[str, Box],
    index: Mapping[str, Report],
    components: Sequence[Report],
    pads: Sequence[Report],
    board: Box,
    allowed: Collection[frozenset[str]],
) -> list[Report]:
    """Findings for the members of a cell whose owner is fixed: a member that leaves the board or overlaps
    the courtyard of another fixed part on its side."""
    owner = cell['owner']
    findings = []
    own = set(cell['slots']) | {owner}
    for ref in cell['slots']:
        if index[ref]['domain']['kind'] == 'Fixed':
            continue  # the part has its own authored pose; the slot only records it
        world = placed(bodies[ref], *pose)
        if not _inside(world, board):
            findings.append(
                dict(
                    id=f'cell:{owner}',
                    severity='error',
                    text=f'{ref} at its slot in the fixed {owner} cell leaves the board',
                )
            )
        for other in components:
            there = fixed_pose(other)
            if (
                there is None
                or other['reference'] in own
                or other['pose']['bottom'] != index[ref]['pose']['bottom']
                or frozenset((ref, other['reference'])) in allowed
            ):
                continue
            if _meet(world, placed(body(other, pads), *there)):
                findings.append(
                    dict(
                        id=f'cell:{owner}',
                        severity='error',
                        text=f'{ref} at its slot in the fixed {owner} cell overlaps the courtyard of fixed {other["reference"]}',
                    )
                )
    return findings


def escape_rooms(
    declared: Mapping[str, Any],
    components: Sequence[Report],
    pads: Sequence[Report],
    rules: Mapping[str, Any],
    layer_mask: int,
    default: Mapping[str, Any] | None = None,
    outline: Mapping[str, Any] | None = None,
) -> tuple[list[Report], list[Report]]:
    """(Board.escape_room / Board.escape_rooms as anchored component exclusions, findings).

    One band per pad row, reason 'escape: ...'. A row is the connected pads whose outer end lies on the
    bounding box of the part's pads (0.3 mm tolerance), so centre pads and inner rows ask for nothing.
    default: {min_pads, reason, exclude} gives every other part with that many connected pads a room; for a
    fixed part a default band that leaves the board or meets another fixed part is dropped and reported
    (an edge connector's outward row), where a declared one is kept for the placer to refuse."""
    index = {c['reference']: c for c in components}
    unknown = sorted(set(declared) - set(index))
    if unknown:
        raise ValueError('escape_room declared for unknown components: ' + ', '.join(unknown))
    lane = rules['track_width_nm'] + rules['clearance_nm']
    board = _box([(v['x'], v['y']) for v in outline['vertices']]) if outline else None
    specs = {ref: dict(spec, declared=True) for ref, spec in declared.items()}
    if default:
        for c in components:
            ref = c['reference']
            if ref in specs or ref in default.get('exclude', ()):
                continue
            if sum(b[4] for b in pad_boxes(c, pads)) >= default['min_pads']:
                specs[ref] = dict(depth_nm=None, sides=None, reason=default['reason'], declared=False)
    result, findings = [], []
    for ref, spec in specs.items():
        c = index[ref]
        boxes = pad_boxes(c, pads)
        if not boxes:
            raise ValueError(f'escape_room({ref}): the footprint has no copper pad')
        bounds = _union(boxes)
        pose, made = fixed_pose(c), 0
        for side, row in pad_rows(boxes, bounds).items():
            if not row or (spec['sides'] is not None and side not in spec['sides']):
                continue
            depth = spec['depth_nm'] if spec['depth_nm'] is not None else escape_depth(len(row), lane, c.get('fanout'))
            band = escape_band(side, row, bounds, depth, lane)
            blocker = None
            if pose is not None and board is not None:
                blocker = band_blocker(band, pose, c, components, pads, board)
            if blocker and not spec['declared']:
                findings.append(
                    dict(
                        id=f'escape:{ref}',
                        severity='info',
                        text=f'no default escape room on side {side} of fixed {ref}: the band meets {blocker}',
                    )
                )
                continue
            if blocker:
                findings.append(
                    dict(
                        id=f'escape:{ref}',
                        severity='error',
                        text=f'declared escape room on side {side} of fixed {ref} meets {blocker}: the fixed pose is not legal',
                    )
                )
            a, b_, c_, d = band
            result.append(
                dict(
                    kind='component',
                    anchor=components.index(c),
                    polygon=dict(vertices=[dict(x=a, y=b_), dict(x=c_, y=b_), dict(x=c_, y=d), dict(x=a, y=d)]),
                    layer_mask=layer_mask,
                    side='B' if c['pose']['bottom'] else 'F',
                    reason=f'escape: {len(row)} pads on side {side} of {ref}, {depth / 1e6:g} mm - {spec["reason"]}',
                    height_nm=-1,
                )
            )
            made += 1
        if not made and spec['declared']:
            raise ValueError(f'escape_room({ref}): no connected pad row on the requested sides')
    return result, findings


def pad_rows(boxes: Iterable[PadBox], bounds: Box) -> dict[str, list[PadBox]]:
    """{side: pad boxes} for N, E, S, W: the connected pads whose outer end lies on that side of the bounding
    box of all pads."""
    x1, y1, x2, y2 = bounds
    rows = {side: [] for side in 'NESW'}
    for b in boxes:
        if not b[4]:
            continue
        # Distance of the pad's outer end to each side of the box; a corner pad counts for the side
        # its long axis points at.
        gaps = dict(N=b[1] - y1, E=x2 - b[2], S=y2 - b[3], W=b[0] - x1)
        near = [side for side, gap in gaps.items() if gap <= 300_000]
        if not near:
            continue
        tall = b[3] - b[1] > b[2] - b[0]
        near.sort(key=lambda side: (gaps[side], (side in 'EW') == tall))
        rows[near[0]].append(b)
    return rows


def escape_depth(row_pads: int, lane: int, fanout: Mapping[str, Any] | None = None) -> int:
    """Default band depth: half the row leaves sideways, lane beside lane; a declared fanout's ring zone if deeper."""
    depth = min(ESCAPE_MAX_NM, max(ESCAPE_MIN_NM, -(-row_pads // 2) * lane))
    if fanout:
        depth = max(depth, fanout['rings'] * fanout['ring_pitch_nm'])
    return depth


def escape_band(side: str, row: Sequence[PadBox], bounds: Box, depth: int, lane: int) -> Box:
    """The box outside one side of the pads, as wide as the row plus a lane at each end and `depth` deep."""
    x1, y1, x2, y2 = bounds
    if side in 'NS':
        lo, hi = min(b[0] for b in row) - lane, max(b[2] for b in row) + lane
        band = (lo, y1 - depth, hi, y1) if side == 'N' else (lo, y2, hi, y2 + depth)
    else:
        lo, hi = min(b[1] for b in row) - lane, max(b[3] for b in row) + lane
        band = (x1 - depth, lo, x1, hi) if side == 'W' else (x2, lo, x2 + depth, hi)
    return band


def band_blocker(
    band: Box,
    pose: tuple[int, int, float],
    part: Mapping[str, Any],
    components: Iterable[Mapping[str, Any]],
    pads: Sequence[Report],
    board: Box,
) -> str | None:
    """What the escape band of a fixed part runs into: 'the board edge', 'fixed <reference>' or None."""
    world, blocker = placed(band, *pose), None
    if not _inside(world, board, slack=-1000):
        blocker = 'the board edge'
    else:
        for other in components:
            there = fixed_pose(other)
            if other is part or there is None or other['pose']['bottom'] != part['pose']['bottom']:
                continue
            if _meet(world, placed(body(other, pads), *there)):
                blocker = 'fixed ' + other['reference']
                break
    return blocker


def cell_extent(
    cell: Mapping[str, Any], index: Mapping[str, Report], pads: Sequence[Report], margin: int
) -> tuple[Box, list[Box]]:
    """What a cell reserves, in its owner's frame: the box around the owner and the members at their slots,
    and one lane for each straight piece of the cell's copper that leaves that box (a trunk stub toward
    the next cell must not turn the whole cell into its bounding box). Courtyards already carry their own
    margin, so the box is exact; a lane is the copper grown by margin (the clearance to foreign copper)."""
    boxes = [body(index[cell['owner']], pads)]
    for ref, (dx, dy, rot) in cell['slots'].items():
        boxes.append(placed(body(index[ref], pads), dx, dy, rot))
    x1, y1, x2, y2 = _union(boxes)
    area = (x1, y1, x2, y2)
    lanes = []
    for track in cell.get('tracks', []):
        half = track['width_nm'] // 2
        for a, b in zip(track['points'], track['points'][1:]):
            lx1, ly1, lx2, ly2 = _box([tuple(a), tuple(b)])
            lanes.append((lx1 - half - margin, ly1 - half - margin, lx2 + half + margin, ly2 + half + margin))
    for via in cell.get('vias', []):
        half = via['diameter_nm'] // 2 + margin
        lanes.append((via['at'][0] - half, via['at'][1] - half, via['at'][0] + half, via['at'][1] + half))
    kept = []
    for lane in lanes:
        if not _inside(lane, area) and not any(_inside(lane, other) for other in kept):
            kept = [other for other in kept if not _inside(other, lane)] + [lane]
    return area, kept


def copper_pieces(cell: Mapping[str, Any], step: int = 250_000) -> list[tuple[str, list[Box]]]:
    """(kind, boxes) per track and via; a track as squares of its width every `step` along it, so a track
    that runs from the cell's area into one of its lanes is seen to be covered by the two together."""
    result = []
    for track in cell.get('tracks', []):
        half, boxes = track['width_nm'] // 2, []
        for (x1, y1), (x2, y2) in zip(track['points'], track['points'][1:]):
            count = max(1, math.ceil(math.hypot(x2 - x1, y2 - y1) / step))
            for k in range(count + 1):
                x, y = x1 + (x2 - x1) * k // count, y1 + (y2 - y1) * k // count  # integer nm
                boxes.append((x - half, y - half, x + half, y + half))
        result.append(('track', boxes))
    for via in cell.get('vias', []):
        half = via['diameter_nm'] // 2
        result.append(('via', [(via['at'][0] - half, via['at'][1] - half, via['at'][0] + half, via['at'][1] + half)]))
    return result


def pad_boxes(component: Mapping[str, Any], pads: Sequence[Report]) -> list[PadBox]:
    """(x1, y1, x2, y2, connected) of every copper pad in the footprint frame."""
    boxes = []
    for pad in pads[component['first_pad'] : component['first_pad'] + component['pad_count']]:
        if pad['kind'] == 'NonPlated':
            continue
        turned = round(pad['angle_udeg'] / 90e6) % 2 == 1
        w, h = (pad['size']['y'], pad['size']['x']) if turned else (pad['size']['x'], pad['size']['y'])
        x, y = pad['local']['x'] + pad['copper_offset']['x'], pad['local']['y'] + pad['copper_offset']['y']
        boxes.append((x - w // 2, y - h // 2, x + w // 2, y + h // 2, pad['net'] >= 0))
    return boxes


def body(component: Mapping[str, Any], pads: Sequence[Report]) -> Box:
    """Courtyard bounding box in the footprint frame (pad extent for a footprint without a closed courtyard)."""
    points = [(v['x'], v['y']) for contour in component['courtyard'] for v in contour['vertices']]
    if not points:
        boxes = pad_boxes(component, pads)
        if not boxes:
            return 0, 0, 0, 0
        return _union(boxes)
    return _box(points)


def placed(box: Sequence[int], dx: int, dy: int, degrees: float) -> Box:
    """A footprint-frame box turned by `degrees` and moved to (dx, dy) in the parent frame."""
    corners = [_turn(x, y, degrees) for x in (box[0], box[2]) for y in (box[1], box[3])]
    x1, y1, x2, y2 = _box(corners)
    return x1 + dx, y1 + dy, x2 + dx, y2 + dy


def fixed_pose(component: Mapping[str, Any]) -> tuple[int, int, float] | None:
    """(x, y, degrees) of a part with a fixed pose at a right angle, else None."""
    if component['domain']['kind'] != 'Fixed':
        return None
    degrees = component['pose']['angle_udeg'] / 1e6
    if degrees % 90:
        return None
    return component['pose']['x'], component['pose']['y'], degrees


def _turn(x, y, degrees):
    """Footprint frame to its parent frame, KiCad convention (positive angle is counter-clockwise on a
    y-down screen)."""
    quarter = round(degrees / 90) % 4
    return ((x, y), (y, -x), (-x, -y), (-y, x))[quarter]


def _box(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def _union(boxes):
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _meet(a, b, slack=1000):
    return a[0] < b[2] - slack and b[0] < a[2] - slack and a[1] < b[3] - slack and b[1] < a[3] - slack


def _inside(inner, outer, slack=1000):
    return (
        inner[0] >= outer[0] - slack
        and inner[1] >= outer[1] - slack
        and inner[2] <= outer[2] + slack
        and inner[3] <= outer[3] + slack
    )


# ---- Part 6b: distances decided by fixed geometry ----
#
# A pin_proximity (decouple) limit is measured on the saved board. Where both pads already have a position that
# cannot move, the distance is known before placement: both parts fixed with At(...); a part and its cell owner, or
# two members of one cell, at their slots (the cell is one rigid body); or a hard relative_placement window between
# the two parts, whose worst and best case bound it. proximity_bounds decides those rows: pass when the bound is
# within the limit, fail when even the best case exceeds it, nothing otherwise. The placer can refuse a slot
# (board edge, a pad, an exclusion), so a cell pass says "provided the member is placed at its slot"; a cell fail
# stands: the slot itself cannot meet the limit. The saved board stays the final
# word. Pad positions follow the engine's convention: on the bottom side local y is mirrored, then the pad is
# turned by the part's angle (counter-clockwise on a y-down board) and moved to its pose. A cell member's pose is
# its owner's plus the turned slot, truncated to the micrometre grid as the placer does.

# How far a computed distance may lie from the saved one: rounding of turned pads, and for a cell whose owner can
# move, the placer's truncation of member positions to the micrometre.
GUARD_NM = dict(fixed=10, cell=3000, window=10)
SAVED_SLACK_NM = 1000  # the saved-board relative_placement check accepts offsets this far outside the window


def placer_window(item: Mapping[str, Any]) -> tuple[list[int] | None, list[int] | None]:
    """(dx, dy) in nm, the offset window of b from a that the placer holds for a relative_placement, or None on an
    axis it leaves free. The engine holds a window per axis, and the saved-board check measures a distance as a
    radius: so a distance limit becomes the square inside its circle, half-side limit / sqrt(2), intersected with
    the author's dx / dy windows. Every offset the placer allows then passes the check."""
    dx, dy, reach = item.get('dx_nm'), item.get('dy_nm'), item.get('max_distance_nm')
    if reach is None:
        return dx, dy
    half = math.floor(reach / math.sqrt(2))
    inner = lambda w: [-half, half] if w is None else [max(w[0], -half), min(w[1], half)]
    return inner(dx), inner(dy)


def proximity_bounds(
    proximity: Iterable[Mapping[str, Any]],
    cells: Iterable[Mapping[str, Any]],
    relative: Iterable[Mapping[str, Any]],
    components: Sequence[Report],
    pads: Sequence[Report],
    outline: Mapping[str, Any] | None = None,
    allowed_overlaps: Iterable[tuple[str, str]] = (),
) -> list[Report]:
    """Rows {id, status, reason, evidence} of the pin_proximity items whose pad distance fixed geometry decides;
    an item it cannot bound with certainty has no row. A cell with a slot that overlaps another slot, leaves the
    board or meets a fixed part decides nothing (its member may be placed elsewhere)."""
    index = {c['reference']: c for c in components}
    cells = [c for c in cells if c['owner'] in index and all(r in index for r in c['slots'])]
    broken = _broken_cells(cells, index, pads, outline, allowed_overlaps)
    rows = []
    for item in proximity:
        ends = [_end(item[k], index, pads) for k in ('a', 'b')]
        if None in ends:
            continue
        found = _fixed(*ends) or _same_cell(*ends, cells, broken, index) or _window(*ends, relative)
        row = found and _proximity_row(item, *found)
        if row:
            rows.append(row)
    return rows


def slot_distance(
    a: str, b: str, cells: Iterable[Mapping[str, Any]], components: Sequence[Report], pads: Sequence[Report]
) -> float | None:
    """The pad-centre distance (nm) of two pins 'REF.PAD' where both parts are fixed or sit in one cell at their
    slots, else None. A preference (circuit/support.py pairs a datasheet need's pads with providers by it), not a
    verdict: cells count here whatever CELLS_DECIDED says."""
    index = {c['reference']: c for c in components}
    ends = [_end(pin, index, pads) for pin in (a, b)]
    if None in ends:
        return None
    cells = [c for c in cells if c['owner'] in index and all(r in index for r in c['slots'])]
    found = _fixed(*ends) or _same_cell(*ends, cells, set(), index, decided=True)
    return found[0] if found else None


def _end(pin, index, pads):
    """(reference, component, [local pad positions with that number]) of 'REF.PIN', or None."""
    ref, _, number = pin.rpartition('.')
    c = index.get(ref)
    if c is None:
        return None
    local = [
        (p['local']['x'], p['local']['y'])
        for p in pads[c['first_pad'] : c['first_pad'] + c['pad_count']]
        if p['number'] == number
    ]
    return (ref, c, local) if local else None


def _pad_at(local, x, y, degrees, bottom):
    """The saved-board position of a pad: mirrored on the bottom, turned, moved (the engine's convention)."""
    lx, ly = local[0], -local[1] if bottom else local[1]
    if degrees % 90 == 0:
        tx, ty = _turn(lx, ly, degrees)
    else:
        a = math.radians(degrees)
        tx, ty = round(math.cos(a) * lx + math.sin(a) * ly), round(-math.sin(a) * lx + math.cos(a) * ly)
    return x + tx, y + ty


def _nearest(a_points, b_points):
    return min(math.hypot(p[0] - q[0], p[1] - q[1]) for p in a_points for q in b_points)


def _fixed(a, b):
    """Both parts fixed with At(...) at a right angle: the exact distance."""
    poses = [fixed_pose(end[1]) for end in (a, b)]
    if None in poses:
        return None
    pa, pb = ([_pad_at(l, *pose, end[1]['pose']['bottom']) for l in end[2]] for end, pose in zip((a, b), poses))
    d = _nearest(pa, pb)
    return d, d, GUARD_NM['fixed'], f'{a[0]} and {b[0]} are both fixed with At(...)'


def _truncated(v):
    """A coordinate on the micrometre grid, truncated towards zero as the placer's integer division does."""
    return (abs(v) // 1000 * 1000) * (1 if v >= 0 else -1)


def _cell_of(ref, cells):
    for cell in cells:
        if ref == cell['owner'] or ref in cell['slots']:
            return cell
    return None


CELLS_DECIDED = False


def _same_cell(a, b, cells, broken, index, decided=None):
    """A part and its cell owner, or two members of one cell, at their slots: the distance in the owner's frame.

    Switched off (CELLS_DECIDED): the placer may refuse a slot, and this geometry has not yet been confirmed
    against a saved board with the members at their slots. Until it is, cell cases are left to the run's own
    "cell slots" report and to the saved-board check. decided=True: on regardless (a preference, not a verdict)."""
    if not (CELLS_DECIDED if decided is None else decided):
        return None
    cell = _cell_of(a[0], cells)
    if cell is None or cell is not _cell_of(b[0], cells) or cell['owner'] in broken:
        return None
    owner = cell['owner']
    if any(end[0] != owner and end[1]['domain']['kind'] == 'Fixed' for end in (a, b)):
        return None  # a member with its own fixed pose: the slot only records it
    pose = fixed_pose(index[owner])
    x, y, degrees = pose if pose else (0, 0, 0.0)  # a cell that moves is one rigid body: any pose gives the distance

    def points(end):
        if end[0] == owner:
            return [_pad_at(l, x, y, degrees, end[1]['pose']['bottom']) for l in end[2]]
        dx, dy, rot = cell['slots'][end[0]]
        tx, ty = _turn(dx, dy, degrees)
        mx, my = _truncated(x + tx), _truncated(y + ty)
        return [_pad_at(l, mx, my, (degrees + rot) % 360, end[1]['pose']['bottom']) for l in end[2]]

    d = _nearest(points(a), points(b))
    where = f'the fixed {owner} cell' if pose else f'the {owner} cell'
    return d, d, GUARD_NM['fixed' if pose else 'cell'], f'{a[0]} and {b[0]} are at their slots in {where}'


def _window(a, b, relative):
    """A hard relative_placement window between the two parts: the best and the worst case over the window and
    every rotation each part may take."""
    item = next((r for r in relative if {r['a'], r['b']} == {a[0], b[0]}), None)
    if item is None or (item['max_distance_nm'] is None and (item['dx_nm'] is None or item['dy_nm'] is None)):
        return None
    first, second = (a, b) if item['a'] == a[0] else (b, a)  # offset: second's origin minus first's
    dx, dy = placer_window(item)  # a distance limit is held as the square inside its circle: the same rule here
    box = None
    if dx is not None and dy is not None:
        box = [v + s for v, s in zip((dx[0], dy[0], dx[1], dy[1]),
                                     (-SAVED_SLACK_NM, -SAVED_SLACK_NM, SAVED_SLACK_NM, SAVED_SLACK_NM))]  # fmt: skip
    reach = None if item['max_distance_nm'] is None else item['max_distance_nm'] + SAVED_SLACK_NM
    upper = lower = None
    for ra in _rotations(first[1]):
        for rb in _rotations(second[1]):
            pa = [_pad_at(l, 0, 0, ra, first[1]['pose']['bottom']) for l in first[2]]
            pb = [_pad_at(l, 0, 0, rb, second[1]['pose']['bottom']) for l in second[2]]
            highs, lows = [], []
            for p in pa:
                for q in pb:
                    v = (q[0] - p[0], q[1] - p[1])
                    high, low = _offset_bounds(v, box, reach)
                    highs.append(high)
                    lows.append(low)
            upper = max(upper or 0.0, min(highs))
            lower = min(lows) if lower is None else min(lower, min(lows))
    said = f'{second[0]} lies in the relative_placement {item["id"]} window from {first[0]} (assumed to hold; it is checked on the saved board too)'
    return lower, upper, GUARD_NM['window'], said


def _rotations(component):
    if component['domain']['kind'] == 'Fixed':
        return [component['pose']['angle_udeg'] / 1e6]
    return sorted({r / 1e6 for r in component['domain']['rotations_udeg']})


def _offset_bounds(v, box, reach):
    """(largest, smallest) |offset + v| for an offset in the box (x1, y1, x2, y2) and within reach of 0."""
    if box is not None:
        corners = [math.hypot(x + v[0], y + v[1]) for x in (box[0], box[2]) for y in (box[1], box[3])]
        high = max(corners)
        nx, ny = min(max(-v[0], box[0]), box[2]), min(max(-v[1], box[1]), box[3])  # the offset nearest -v
        low = math.hypot(nx + v[0], ny + v[1])
        if reach is not None:
            high = min(high, reach + math.hypot(*v))
        return high, low
    return reach + math.hypot(*v), max(0.0, math.hypot(*v) - reach)


def _proximity_row(item, lower, upper, guard, basis):
    limit = item['maximum_nm']
    pins = f'{item["a"]} to {item["b"]}'
    exact = upper - lower < 1
    span = f'{upper / 1e6:.3f} mm' if exact else f'{lower / 1e6:.3f}..{upper / 1e6:.3f} mm'
    evidence = dict(
        decided='fixed geometry',
        basis=basis,
        distance_nm=[round(lower), round(upper)],
        maximum_nm=limit,
        guard_nm=guard,
        note='decided from fixed geometry before placement; the saved board measures the pad centres again',
    )
    head = f'{pins} is {span} (pad centres; {basis}), limit {limit / 1e6:g} mm'
    if upper + guard <= limit:
        if 'slots' in basis:  # the placer may refuse a slot: a pass holds only where the member is put there
            evidence['provided'] = 'each cell member is placed at its slot'
            return dict(
                id=item['id'],
                status='pass',
                reason=f'{head}: passes provided the member is placed at its slot (decided from fixed geometry; '
                'the run reports members off their slot, and the saved board decides)',
                evidence=evidence,
            )
        return dict(id=item['id'], status='pass', reason=f'{head}: decided from fixed geometry', evidence=evidence)
    if lower - guard > limit:
        return dict(
            id=item['id'],
            status='fail',
            reason=f'{head}: it cannot be met (decided from fixed geometry): move the fixed position or the slot',
            evidence=evidence,
        )
    return None


def _broken_cells(cells, index, pads, outline, allowed_overlaps):
    """Owners of cells whose slots overlap each other or, for a fixed owner, leave the board or meet a fixed part."""
    allowed = {frozenset(pair) for pair in allowed_overlaps}
    board = _box([(v['x'], v['y']) for v in outline['vertices']]) if outline else None
    broken = set()
    for cell in cells:
        owner = cell['owner']
        bodies = {owner: body(index[owner], pads)}
        for ref, (dx, dy, rot) in cell['slots'].items():
            bodies[ref] = placed(body(index[ref], pads), dx, dy, rot)
        problems = slot_overlaps(owner, bodies, allowed)
        pose = fixed_pose(index[owner])
        if pose is not None and board is not None:
            problems += fixed_cell_findings(cell, pose, bodies, index, list(index.values()), pads, board, allowed)
        if pose is None and index[owner]['domain']['kind'] == 'Fixed':
            problems.append('fixed at an angle that is no right angle')
        if problems:
            broken.add(owner)
    return broken


def loose_relations(
    pin_proximity: Iterable[Mapping[str, Any]],
    relative_placement: Iterable[Mapping[str, Any]],
    cells: Iterable[Mapping[str, Any]],
    fixed: Collection[str],
) -> list[Report]:
    """Findings (notes, not failures) for the distance rules between two parts that both stay free: the placer
    pulls such parts together but does not hold the limit, which only the saved board checks. A part is held when
    it is fixed, or a member of a cell whose owner is fixed; two parts of one cell keep their slots. The note
    suggests a cell or a fixed anchor."""
    cell_of, held = {}, set(fixed)
    for cell in cells:
        group = {cell['owner'], *cell['slots']}
        for ref in group:
            cell_of[ref] = cell['owner']
        if cell['owner'] in fixed:
            held |= group
    rows = [
        (i['id'], i['a'].rpartition('.')[0], i['b'].rpartition('.')[0], i['maximum_nm'] / 1e6) for i in pin_proximity
    ]
    rows += [(i['id'], i['a'], i['b'], (i.get('max_distance_nm') or 0) / 1e6) for i in relative_placement]
    findings = []
    for id, a, b, mm in rows:
        if a == b or a in held or b in held or (a in cell_of and cell_of.get(a) == cell_of.get(b)):
            continue
        limit = f'its {mm:g} mm limit' if mm else 'its window'
        findings.append(
            dict(
                id=id,
                severity='note',
                text=f'{a} and {b} are both free: {limit} is only a pull while placing, checked on the saved board '
                f'afterwards; to hold it, put {b} in a cell of {a} (board.cell) or fix one of them',
            )
        )
    return findings


# ---- Part 6c: layout readiness of a compiled design ----
#
# Authoring errors that cost a whole placement and routing round when they are found only on the routed board:
# a window too small for its parts, a cell slot that touches its owner, cell copper narrower than its net allows,
# a net whose minimum width does not fit its own pad. They are decided here from the compiled design alone.
# Severity 'error' is a certain failure (the routed board cannot pass, or the part cannot be placed), 'warning' a
# likely one; `pcbdc check` prints them and a run records them in its report (`readiness`). They are not part of the compiled bundle.

FULL_WINDOW, CROWDED_WINDOW = 1.0, 0.7  # courtyard area over free window area
RELATIVE_CROWDED = 0.45  # the same around an anchor (a bounding box of the held window: it counts corners too)
TOUCH_NM = 20_000  # a slot this close to its owner or a sibling counts as touching


def layout_readiness(design: Mapping[str, Any]) -> list[Report]:
    """Findings {id, severity, text, check} on a compiled design (design.json as a dict): crowded or over-full
    placement windows, slots that touch, cell copper narrower than its net, nets wider than their pads. Courtyards
    are bounding boxes."""
    comps, pads = design['components'], design['pads']
    intent = json.loads(design.get('intent_json') or '{}')
    findings = window_fill(design)
    findings += relative_fill(design, intent)
    findings += touching_slots(intent.get('cells', []), comps, pads)
    findings += narrow_cell_copper(intent.get('cells', []), design['nets'])
    findings += wide_nets(design)
    return findings


def window_fill(design: Mapping[str, Any]) -> list[Report]:
    """Per placement window (a Region domain: where a part's origin may lie) smaller than half the board: the
    courtyard area of the parts that must lie in it, over the area their courtyards can reach (the window grown by
    the largest half courtyard, on the board) less the fixed courtyards there. Over FULL_WINDOW is an error (some
    part finds no legal pose, on every seed); over CROWDED_WINDOW a warning (placement starts fail, most poses are
    rejected)."""
    comps, pads = design['components'], design['pads']
    board = _box([(v['x'], v['y']) for v in design['outline']['vertices']])
    board_area = _area(board)
    windows = {}
    for i, c in enumerate(comps):
        if c['domain']['kind'] != 'Region' or len(c['domain'].get('points', [])) < 2:
            continue
        a, b = c['domain']['points'][:2]
        window = (min(a['x'], b['x']), min(a['y'], b['y']), max(a['x'], b['x']), max(a['y'], b['y']))
        windows.setdefault(window, []).append(i)
    fixed = [placed(body(c, pads), *fixed_pose(c)) for c in comps if fixed_pose(c) is not None]
    findings = []
    for window, members in sorted(windows.items()):
        if _area(window) >= 0.5 * board_area:
            continue
        inside = sorted({i for w, parts in windows.items() if _inside(w, window) for i in parts})
        boxes = [body(comps[i], pads) for i in inside]
        reach = max(max(b[2] - b[0], b[3] - b[1]) for b in boxes) // 2
        space = _clip((window[0] - reach, window[1] - reach, window[2] + reach, window[3] + reach), board)
        free = _area(space) - sum(_area(_clip(f, space)) for f in fixed)
        ratio = sum(_area(b) for b in boxes) / free if free > 0 else math.inf
        if ratio <= CROWDED_WINDOW:
            continue
        names = [comps[i]['reference'] for i in inside]
        mm = '..'.join(f'({window[k] / 1e6:g}, {window[k + 1] / 1e6:g})' for k in (0, 2))
        severity = 'error' if ratio > FULL_WINDOW else 'warning'
        findings.append(dict(
            id=f'window:{names[0]}', severity=severity, check='window-fill',
            text=f'the window {mm} of {", ".join(names[:6])}{" and more" if len(names) > 6 else ""}: their courtyards '
            f'take {100 * ratio:.0f} % of the {free / 1e12:.1f} mm2 they can reach'
            + ('; some part finds no legal pose' if severity == 'error' else '; placement starts may fail and most '
               'poses are rejected')
            + ': widen the window or move a part out of it',
        ))  # fmt: skip
    return findings


def relative_fill(design: Mapping[str, Any], intent: Mapping[str, Any]) -> list[Report]:
    """Per anchor part with relative_placement rows: the window the placer holds around it (placer_window, grown by
    each part's half courtyard) against what must lie there: the anchor, its cell members at their slots and every
    part held to it. Over RELATIVE_CROWDED a warning: placement starts fail with "no legal pose" for one of them; over
    FULL_WINDOW an error. Only rows with both a dx and a dy window (or a distance) count."""
    comps, pads = design['components'], design['pads']
    index = {c['reference']: c for c in comps}
    slots = {cell['owner']: cell['slots'] for cell in intent.get('cells', [])}
    held = defaultdict(list)
    for item in intent.get('relative_placement', []):
        dx, dy = placer_window(item)
        if dx and dy and item['a'] in index and item['b'] in index:
            held[item['a']].append((item['b'], dx, dy))
    findings = []
    for anchor, rows in sorted(held.items()):
        own = [body(index[anchor], pads)] + [
            placed(body(index[ref], pads), dx, dy, rot)
            for ref, (dx, dy, rot) in slots.get(anchor, {}).items()
            if ref in index
        ]
        space = _union(own)
        need = sum(_area(b) for b in own)
        for ref, (x1, x2), (y1, y2) in rows:
            b = body(index[ref], pads)
            hw, hh = (b[2] - b[0]) // 2, (b[3] - b[1]) // 2
            space = _union([space, (x1 - hw, y1 - hh, x2 + hw, y2 + hh)])
            need += _area(b) if ref not in slots.get(anchor, {}) else 0
        ratio = need / _area(space) if _area(space) else math.inf
        if ratio <= RELATIVE_CROWDED:
            continue
        names = sorted({r for r, _, _ in rows})
        severity = 'error' if ratio > FULL_WINDOW else 'warning'
        findings.append(dict(
            id=f'window:{anchor}', severity=severity, check='window-fill',
            text=f'{", ".join(names[:5])}{" and more" if len(names) > 5 else ""} must lie within their distance of '
            f'{anchor}: with {anchor} and its cell that takes {100 * ratio:.0f} % of the '
            f'{_area(space) / 1e12:.0f} mm2 around it; placement starts may fail with "no legal pose" for one of '
            'them: allow a larger distance, or put the part in the cell',
        ))  # fmt: skip
    return findings


def touching_slots(
    cells: Iterable[Mapping[str, Any]], components: Sequence[Report], pads: Sequence[Report]
) -> list[Report]:
    """Cell members whose courtyard at its slot touches (within TOUCH_NM, overlaps excluded: slot_overlaps reports
    those) the owner's or a sibling's courtyard: the placer may refuse the slot and place the member beside it."""
    index = {c['reference']: c for c in components}
    findings = []
    for cell in cells:
        owner = cell['owner']
        if owner not in index:
            continue
        bodies = {owner: body(index[owner], pads)}
        for ref, (dx, dy, rot) in cell['slots'].items():
            if ref in index:
                bodies[ref] = placed(body(index[ref], pads), dx, dy, rot)
        names = list(bodies)
        for k, a in enumerate(names):
            for b in names[k + 1 :]:
                gap = _gap(bodies[a], bodies[b])
                if gap is not None and gap <= TOUCH_NM and not _meet(bodies[a], bodies[b]):
                    findings.append(dict(
                        id=f'cell:{owner}', severity='note', check='cell-slot',
                        text=f'{b} at its slot touches the courtyard of {a} in the {owner} cell (gap {gap / 1e6:.2f} mm): '
                        f'the placer may refuse the slot on every seed and put {b} beside it; move the slot '
                        f'{(TOUCH_NM - gap) / 1e6 + 0.05:.2f} mm away',
                    ))  # fmt: skip
    return findings


def narrow_cell_copper(cells: Iterable[Mapping[str, Any]], nets: Sequence[Report]) -> list[Report]:
    """Authored cell tracks narrower than their net's minimum width: every routed board fails the KiCad check."""
    width = {n['name']: n.get('width_nm') or 0 for n in nets}
    findings = []
    for cell in cells:
        for track in cell.get('tracks', []):
            need = width.get(track['net'], 0)
            if track['width_nm'] < need:
                findings.append(dict(
                    id=f'cell:{cell["owner"]}', severity='error', check='cell-copper',
                    text=f'a {track["net"]} track of the {cell["owner"]} cell is {track["width_nm"] / 1e6:g} mm wide; the '
                    f'net\'s minimum is {need / 1e6:g} mm, so KiCad rejects every routed board: widen the track or '
                    'declare a narrower neck for the net',
                ))  # fmt: skip
    return findings


def wide_nets(design: Mapping[str, Any]) -> list[Report]:
    """Nets whose minimum width is larger than the smaller side of one of their pads: the router must neck the net
    at that pad, and without a declared neck the pad may stay unjoined."""
    nets, comps = design['nets'], design['components']
    worst = {}
    for pad in design['pads']:
        n = pad['net']
        if n < 0 or pad['kind'] == 'NonPlated':
            continue
        narrow = min(pad['size']['x'], pad['size']['y'])
        if (nets[n].get('width_nm') or 0) > narrow and (n not in worst or narrow < worst[n][0]):
            worst[n] = (narrow, comps[pad['component']]['reference'] + '.' + pad['number'])
    return [
        dict(id=f'width:{nets[n]["name"]}', severity='warning', check='net-width',
             text=f'{nets[n]["name"]} has a minimum width of {nets[n]["width_nm"] / 1e6:g} mm, wider than pad {pad} '
             f'({narrow / 1e6:g} mm): declare a neck at that pad (a narrower width there) or the pad may stay unjoined')
        for n, (narrow, pad) in sorted(worst.items())
    ]  # fmt: skip


def _gap(a: Box, b: Box) -> int | None:
    """Gap between two boxes facing each other along one axis (None when they do not face each other)."""
    dx, dy = max(a[0] - b[2], b[0] - a[2]), max(a[1] - b[3], b[1] - a[3])
    if dx > 0 and dy > 0:
        return None
    return max(dx, dy, 0)


def _clip(a: Box, b: Box) -> Box:
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def _area(box: Box) -> float:
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


# ---- Part 7: pin locality ----


def localize_pins(candidate: Candidate, *, max_move_mm: float = 3, max_proposals: int = 64) -> Report:
    """Move parts a little so that pins declared to be near each other (intent pin_proximity) are.

    Adjust movable source parts before copper exists; preserve met contracts.
    Every proposal uses the native placement audit. Fixed poses, orientation,
    side, domains, courtyard/board/keepout rules remain authoritative. This
    bounded local correction is not a global placement feasibility solver.
    """
    if (
        not math.isfinite(max_move_mm)
        or not 0 < max_move_mm <= 10
        or type(max_proposals) is not int
        or not 1 <= max_proposals <= 256
    ):
        raise ValueError('Invalid bounded pin-locality correction budget')
    if candidate.copper():
        raise ValueError('Locality correction requires placement before copper')
    started = time.perf_counter()
    design = candidate.database.design
    rows = json.loads(design['intent_json']).get('pin_proximity', [])
    pins = {}
    for i, pad in enumerate(design['pads']):
        ref = design['components'][pad['component']]['reference']
        pins.setdefault(ref + '.' + pad['number'], []).append(i)

    def distance(row, pads):
        return min(
            math.hypot(pads[a].x - pads[b].x, pads[a].y - pads[b].y) for a in pins[row['a']] for b in pins[row['b']]
        )

    tested = 0
    changes = []
    for row in rows:
        pads = candidate.pads()
        old_distances = [distance(r, pads) for r in rows]
        if distance(row, pads) <= row['maximum_nm']:
            continue
        a, b = min(
            ((a, b) for a in pins[row['a']] for b in pins[row['b']]),
            key=lambda pair: math.hypot(pads[pair[0]].x - pads[pair[1]].x, pads[pair[0]].y - pads[pair[1]].y),
        )
        component = design['pads'][a]['component']
        domain = design['components'][component]['domain']
        if domain['kind'] != 'Region' or tested >= max_proposals:
            continue
        old = candidate.poses()[component].dictionary()
        direction = math.atan2(pads[a].y - pads[b].y, pads[a].x - pads[b].x)
        accepted = False
        for fraction in (0.65, 0.85, 0.98):
            for degrees in (0, 15, -15, 30, -30, 45, -45, 60, -60, 90, -90, 120, -120, 150, -150, 180):
                if tested >= max_proposals:
                    break
                radius = row['maximum_nm'] * fraction
                angle = direction + math.radians(degrees)
                x = round(old['x'] + pads[b].x + radius * math.cos(angle) - pads[a].x)
                y = round(old['y'] + pads[b].y + radius * math.sin(angle) - pads[a].y)
                lo, hi = domain['points']
                if not lo['x'] <= x <= hi['x'] or not lo['y'] <= y <= hi['y']:
                    continue
                if math.hypot(x - old['x'], y - old['y']) > max_move_mm * 1e6:
                    continue
                tested += 1
                candidate.set_pose(component, dict(old, x=x, y=y))
                if candidate.placement_report()['status'] == 'native-legalized':
                    current = candidate.pads()
                    preserved = all(
                        before > r['maximum_nm'] or distance(r, current) <= r['maximum_nm']
                        for r, before in zip(rows, old_distances)
                    )
                    if preserved and distance(row, current) <= row['maximum_nm']:
                        changes.append(
                            dict(
                                id=row['id'],
                                reference=design['components'][component]['reference'],
                                before=old,
                                after=candidate.poses()[component].dictionary(),
                                distance_before_nm=distance(row, pads),
                                distance_after_nm=distance(row, current),
                            )
                        )
                        accepted = True
                        break
                candidate.set_pose(component, old)
            if accepted or tested >= max_proposals:
                break
    pads = candidate.pads()
    unmet = [
        dict(id=r['id'], distance_nm=distance(r, pads), maximum_nm=r['maximum_nm'])
        for r in rows
        if distance(r, pads) > r['maximum_nm']
    ]
    return dict(
        proposals=tested,
        changes=changes,
        unmet=unmet,
        elapsed_s=time.perf_counter() - started,
        status='locality-met' if not unmet else 'locality-partial',
    )
