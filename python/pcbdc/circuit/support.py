# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a part's datasheet asks for around it: support requirements, stated once with the part's device model and
checked on every board that fits the part.

A datasheet asks for parts around its device: a capacitor at each supply pin, an inductor of a given value between
two pins, a resistor that sets a current limit, a pull-up on an open-drain line. A need states one such obligation
in the pads of the part, with the section it comes from. It is part of the device model (Device.needing), so it
adds one requirement per need, circuit:support:REF:NAME, automatically when the device is fitted.

    RP = ic(dict(...), evidence=EV).needing(
        bypass('VREG_VIN', to='GND', farads=(4.7e-6, None), within_mm=2.0, source='RP2350 6.1.6, 6.3.8.2'),
        bypass('IOVDD', to='GND', farads=(100e-9, None), level='should', source='minimal design: 100 nF per pin'),
        series('VREG_LX', 'VREG_FB', kind='link', value=(2.64e-6, 3.96e-6), props=dict(ohms=(None, 0.25)),
               source='RP2350 6.3.8.2: 3.3 uH +-20 %, DCR <= 250 mohm'),
        pull('SDA', to='VDD', ohms=(160, None), source='IOL 20 mA at 0.4 V'))

The three kinds:

    bypass  capacitors directly between a pad and its return. each=True (default): every pad has a capacitor of
            its own; each=False: the capacitors there together (a bulk bank, shared)
    series  one part of a kind (capacitor, resistor, link: inductor, ferrite) directly between two pads
    pull    the resistor network between a pad and a rail: shared by nature (one bus pull-up serves every device)

A provider is found in the wiring, never named: a fitted part of the right kind between the two nodes, where nets
joined through a zero-ohm link (a net tie, a 0R) are one node. An exclusive provider (bypass each=True, series)
serves one need on the whole board: two devices that each ask for a capacitor of their own on one rail need two.
Binding is a matching over all exclusive needs of a board, so a capacitor claimed by one pin cannot also satisfy
another. A row fails when a slot has no provider, names what was there instead (another value, already taken),
and is unverified where a value or property rests on part data nobody stated or reviewed.

A need with within_mm also asks that its provider sit that close (pad centres) to the pad, or to the pad `near`
names. The netlist cannot say where a part is, so this is a layout requirement: when a board is compiled, bind()
pairs each slot with a provider (preferring pairs the board already relates and cell slots nearest the pad),
declares circuit:support:REF:NAME@PAD as a pin_proximity (measured on the saved board, pulled together by the
placer) and records the pairing in the declaration, so the netlist row names the same provider.

A pad distance says nothing about the copper between the two. A need may also limit that copper: path_mm, the
routed length from the pad to its provider (for series, on each side), and loop_nh (bypass), the inductance of that
copper plus the return from the provider's other pad to the device's return pad (the `to` role's only pad, or the
pad `returns` names). Each bound pair then declares circuit:support:REF:NAME@PAD:path and :loop (check
'routed-path'), which pcbdc.sim.extract.support_paths measures on the saved board:

    bypass('VREG_VOUT', to='GND', farads=(4.7e-6, None), within_mm=2.0, path_mm=4.0, loop_nh=3.0, source='...')

Parts
  1. Needs: bypass, series, pull
  2. On a board: declare (from Board.add and board.device), the record kept in intent['circuit_support']
  3. Rows: the evaluator, providers, matching
  4. Layout: bind, at compile time
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pcbdc.board import DesignError, Hard, Soft
from pcbdc.circuit.contracts import row
from pcbdc.circuit.devices import Device, claim
from pcbdc.circuit.graph import settle, si
from pcbdc.circuit.spec import evaluator

if TYPE_CHECKING:
    from pcbdc.board import Board, Report
    from pcbdc.circuit.graph import Check, Element, Graph
    from pcbdc.circuit.spec import Spec

__all__ = ['bypass', 'pull', 'series']

KEY = 'circuit_support'
LEVELS = dict(must=Hard, should=Soft)  # the datasheet's own word: a requirement, or a recommendation
VALUE = dict(capacitor='farads', resistor='ohms', link='henries')  # the property `value` bounds, per provider kind
UNIT = dict(farads='F', ohms='ohm', henries='H', i_max='A', v_rated='V', esr_ohms='ohm', esl_henries='H')
Bounds = tuple[float | None, float | None]  # (min, max), either None


# ---- Part 1: needs ----


def bypass(
    pads: str | Iterable[str],
    *,
    to: str,
    farads: Bounds,
    each: bool = True,
    own: bool = True,
    name: str | None = None,
    props: Mapping[str, Bounds] | None = None,
    within_mm: float | None = None,
    near: str | None = None,
    beside: str | None = None,
    path_mm: float | None = None,
    loop_nh: float | None = None,
    returns: str | None = None,
    when: str | Iterable[str] = (),
    unless: tuple[str, str] | None = None,
    level: str = 'must',
    source: str,
    text: str = '',
) -> Report:
    """A capacitor between each pad (a role or a pad number) and `to`, within `farads`: one of its own (own=True),
    or any, also one another pad or part uses (own=False: "100 nF close to the pin"; within_mm then does the work).
    each=False: the capacitors there summed, shared. props: further bounds on each ({'esr_ohms': (None, 0.05)}).
    path_mm: the routed copper from the pad to its capacitor at most this long; loop_nh: that copper and the return
    from the capacitor's other pad to `to` (or to `returns`, when `to` has several pads) at most this inductance."""
    need = _need(
        'bypass', name, pads, to, 'capacitor', farads, each, props, within_mm, near, when, unless, level, source, text
    )
    return dict(need, own=bool(own), beside=beside, **_limits('bypass', each, path_mm, loop_nh, returns))


def series(
    a: str,
    b: str,
    *,
    kind: str,
    value: Bounds | None = None,
    name: str | None = None,
    props: Mapping[str, Bounds] | None = None,
    within_mm: float | None = None,
    near: str | None = None,
    beside: str | None = None,
    path_mm: float | None = None,
    when: str | Iterable[str] = (),
    unless: tuple[str, str] | None = None,
    level: str = 'must',
    source: str,
    text: str = '',
) -> Report:
    """One part of `kind` (capacitor, resistor, link) of its own directly between pads a and b; value bounds its
    farads, ohms or henries, props anything else its model states ({'ohms': (None, 0.25), 'i_max': (1.5, None)}).
    path_mm: the routed copper on each side (a to the part, the part to b) at most this long."""
    need = _need('series', name, a, b, kind, value, False, props, within_mm, near, when, unless, level, source, text)
    return dict(need, own=True, beside=beside, **_limits('series', True, path_mm))


def pull(
    pad: str,
    *,
    to: str,
    ohms: Bounds,
    name: str | None = None,
    when: str | Iterable[str] = (),
    unless: tuple[str, str] | None = None,
    level: str = 'must',
    source: str,
    text: str = '',
) -> Report:
    """The resistor network between a pad and `to` (a pad of the part on the rail it is pulled to), within ohms:
    every pull-up on the net counts, wherever it is and whoever fitted it."""
    return _need('pull', name, pad, to, 'resistor', ohms, False, None, None, None, when, unless, level, source, text)


def _need(what, name, pads, to, kind, value, each, props, within_mm, near, when, unless, level, source, text):
    pads = [str(pads)] if isinstance(pads, (str, int)) else [str(p) for p in pads]
    if level not in LEVELS or kind not in VALUE or not pads or not source:
        raise DesignError(f'{what}: needs pads, a source, level among {sorted(LEVELS)} and kind among {sorted(VALUE)}')
    if within_mm is not None and not (math.isfinite(within_mm) and within_mm > 0):
        raise DesignError(f'{what}: within_mm is a positive distance')
    return dict(
        what=what,
        name=name or f'{what}:{"+".join(pads)}',
        pads=pads,
        to=str(to),
        kind=kind,
        value=_bounds(value),
        each=bool(each),
        props={key: _bounds(bounds) for key, bounds in (props or {}).items()},
        within_mm=within_mm,
        near=None if near is None else str(near),
        when=[str(when)] if isinstance(when, (str, int)) else [str(w) for w in when],
        unless=None if unless is None else [str(unless[0]), str(unless[1])],
        own=False,
        beside=None,
        level=level,
        source=source,
        note=text,
    )


def _limits(what, each, path_mm=None, loop_nh=None, returns=None):
    """The limits on the routed copper a need states, only those stated (a need without them is stored as before)."""
    found = {}
    for key, value in (('path_mm', path_mm), ('loop_nh', loop_nh)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not (math.isfinite(value) and value > 0):
            raise DesignError(f'{what}: {key} is a positive limit')
        found[key] = float(value)
    if found and not each:
        raise DesignError(f'{what}: path_mm and loop_nh judge the copper to the capacitor of each pad: each=True')
    if returns is not None:
        if 'loop_nh' not in found:
            raise DesignError(f'{what}: returns= names the pad the return of loop_nh ends at; state loop_nh')
        found['returns'] = str(returns)
    return found


def _bounds(value):
    low, high = value if value is not None else (None, None)
    return [None if low is None else float(low), None if high is None else float(high)]


def slotted(item: Mapping[str, Any]) -> bool:
    """A need with one provider per pad (bypass each=True) or one in all (series), rather than a network or a sum."""
    return item['what'] == 'series' or (item['what'] == 'bypass' and item['each'])


def exclusive(item: Mapping[str, Any]) -> bool:
    """A need whose provider serves it alone: a capacitor of its own per pin, a series part."""
    return slotted(item) and item.get('own', True)


# ---- Part 2: on a board ----


def declare(spec: Spec, ref: str, device: Device) -> None:
    """Declare the needs of the device model at a board reference (Board.add with a Part's model, board.device):
    one requirement each, Hard for 'must' and Soft for 'should'. A later model at the same reference replaces the
    earlier one's declarations. Roles resolve to their pads here, so the record names pads (REF.PAD) only."""
    board = spec.board
    numbers = {pin.number for pin in board.components[ref].pin_map.values()}

    def pads(name):
        found = list(device.roles[name]) if name in device.roles else [name] if name in numbers else None
        if not found:
            raise DesignError(f'{ref}: a need names {name}, neither a role of its {device.kind} model nor a pad')
        return [f'{ref}.{pad}' for pad in found]

    old = {item['id'] for item in board.intent.get(KEY, ()) if item['ref'] == ref}
    if old:
        board.intent[KEY] = [item for item in board.intent[KEY] if item['id'] not in old]
        board.intent['requirements'] = [r for r in board.intent['requirements'] if r['id'] not in old]
    for need in device.needs:
        pins = [pin for name in need['pads'] for pin in pads(name)]
        limits = {}
        if 'loop_nh' in need:  # the loop closes at one pad: the return role's only pad, or the one `returns` names
            back = pads(need.get('returns') or need['to'])
            if len(back) != 1:
                raise DesignError(
                    f'{ref} {need["name"]}: loop_nh needs one return pad, {need.get("returns") or need["to"]} has '
                    f'{", ".join(back)}: name the pad the return current goes back to with returns='
                )
            limits['returns'] = back[0]
        spec.declare(
            KEY,
            f'circuit:support:{ref}:{need["name"]}',
            LEVELS[need['level']],
            f'{ref} {need["name"]}: {need["note"] or describe(need)} ({need["source"]})',
            ref=ref,
            model={key: value for key, value in device.to_dict().items() if key in ('kind', 'roles', 'evidence')},
            **{
                key: value
                for key, value in need.items()
                if key not in ('pads', 'to', 'near', 'when', 'unless', 'returns')
            },
            **limits,
            pins=pins,
            to=pads(need['to'])[0],
            near=need['near'] and pads(need['near'])[0],
            when=[pin for name in need['when'] for pin in pads(name)],
            unless=need['unless'] and [pads(name)[0] for name in need['unless']],
        )


def describe(need: Mapping[str, Any]) -> str:
    """A need in words: 'a capacitor 4.7 uF or more to GND at each of IOVDD'."""
    unit = UNIT[VALUE[need['kind']]]
    low, high = need['value']
    span = (
        f'{si(low, unit)}..{si(high, unit)}'
        if low is not None and high is not None
        else f'{si(low, unit)} or more'
        if low is not None
        else f'{si(high, unit)} or less'
        if high is not None
        else 'of any value'
    )
    pads = ', '.join(need.get('pads') or need['pins'])
    if need['what'] == 'pull':
        return f'{pads} pulled to {need["to"]} through {span}'
    if need['what'] == 'series':
        return f'a {need["kind"]} of {span} between {pads} and {need["to"]}'
    whose = 'at each of' if need['each'] else 'together at'
    return f'capacitance {span} to {need["to"]} {whose} {pads}'


# ---- Part 3: rows ----


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per need: providers bound over the whole board (match), each judged against the need."""
    items = list(items)
    node = _nodes(graph)
    plans = {item['id']: _plan(graph, node, item) for item in items}
    chosen = assign(
        [(item, pin, plans[item['id']]['offers'][pin]) for item in items for pin in plans[item['id']]['slots']],
        lambda item, pin, offer: (offer['ref'] != item.get('bound', {}).get(pin), _grade(offer)),
    )
    rows = []
    for item in items:
        plan = plans[item['id']]
        checks = plan['checks'] + [_slot(item, pin, plan, chosen) for pin in plan['slots']]
        usable = {o['ref'] for pin in plan['slots'] for o in plan['offers'][pin] if o['status'] != 'fail'}
        if 'bound' not in item and len(usable) > 1 and all(c['status'] != 'fail' for c in checks):
            # Several parts would do: which one serves which pad only the layout says (bind, at compile time).
            whose = f'a {item["kind"]}' + (' of its own' if exclusive(item) else '')
            checks = [c if c['what'] != 'slot' else {**c, 'note': ''} for c in checks]
            first, many = plan['slots'][0], len(plan['slots']) > 1
            who = f'each of {len(plan["slots"])} pads finds' if many else f'{first} finds'
            checks[-1]['note'] = (
                f'{item["ref"]} {item["name"]}: {who} {whose} on {plan["where"][first][0]} among {len(usable)}; '
                'the layout pairs them when compiled'
            )
        rows.append(row(graph, item['id'], checks, need=item['name'], level=item['level'], source=item['source']))
    return rows


def _nodes(graph: Graph) -> Callable[[str], str]:
    """node(pin or net) -> the node standing for it: nets joined through zero-ohm links are one."""
    parent = {}

    def root(n):
        while n in parent:
            n = parent[n]
        return n

    for e in graph.elements:
        if e.kind == 'R' and e.b is not None and e.value.get('ohms') == 0 and root(e.a) != root(e.b):
            parent[max(root(e.a), root(e.b))] = min(root(e.a), root(e.b))

    def node(pin):
        ref, dot, pad = pin.rpartition('.')
        if dot and ref in graph.parts:
            return root(graph.parts[ref]['pads'].get(pad) or pin)
        return root(pin)

    return node


def _plan(graph, node, item):
    """What one need asks of this netlist: checks that decide it alone, and its slots {pin: offers} to match."""
    ref, base = item['ref'], dict(what='support', ref=item['ref'], need=item['name'])
    part = graph.parts.get(ref)
    if part is None or not part['populated']:
        return dict(
            checks=[dict(base, status='pass', note=f'{ref} is not fitted: nothing is needed')], slots=[], offers={}
        )
    idle = [f'{pin} is not connected' for pin in item['when'] if not _connected(graph, node, pin)]
    if item['unless'] and node(item['unless'][0]) == node(item['unless'][1]):
        idle.append(f'{item["unless"][0]} is on {node(item["unless"][1])}')
    if idle:
        note = f'{ref} {item["name"]} does not apply: {", ".join(idle)}'
        return dict(checks=[dict(base, status='pass', note=note)], slots=[], offers={})
    model = Device.from_dict(item['model']) if item.get('model') else graph.devices.get(ref)
    owner = claim(ref, model, part['fitted'], 'pads', [pin.rpartition('.')[2] for pin in (*item['pins'], item['to'])])
    checks = [settle(dict(base, what='need pads'), [owner])]
    if item['what'] == 'pull':
        a, b = node(item['pins'][0]), node(item['to'])
        found = dict(graph.resistance(a, b, min_ohm=item['value'][0], max_ohm=item['value'][1]), need=item['name'])
        said = f'{ref} {item["name"]}: '
        if found['status'] == 'pass':
            found['note'] = f'{said}{a} to {b} is {si(found["ohms"], "ohm")} through {", ".join(found["parts"])}'
        elif found['status'] == 'fail':
            found['reason'] = said + found['reason']
        return dict(checks=[*checks, found], slots=[], offers={})
    pins = item['pins'] if item['what'] == 'bypass' else item['pins'][:1]
    offers = {pin: _offers(graph, node, item, pin) for pin in pins}
    where = {pin: (node(pin), node(item['to'])) for pin in pins}
    if not slotted(item):
        checks.append(_bank(item, pins, offers))
        return dict(checks=checks, slots=[], offers=offers, where=where)
    return dict(checks=checks, slots=pins, offers=offers, where=where)


def _connected(graph, node, pin):
    """A pad on a net that another fitted part also reaches."""
    ref, _, pad = pin.rpartition('.')
    at = graph.parts[ref]['pads'].get(pad)
    return at is not None and any(r != ref for r, _ in graph.pads_on(at))


def _offers(graph, node, item, pin) -> list[Check]:
    """Every fitted part directly between the pin's node and the need's return node, judged against the need:
    pass, fail (another kind, another value: with the reason) or unverified (a value nobody stated or reviewed)."""
    a, b, owner = node(pin), node(item['to']), item['ref']
    if a == b:
        return []
    want, found = 'C' if item['kind'] == 'capacitor' else 'R', {}
    for e in graph.elements:
        part = graph.device(e.ref)[0]
        if part != owner and e.b is not None and {node(e.a), node(e.b)} == {a, b} and part not in found:
            found[part] = _judge(graph, item, e, want)
    for ref, record in graph.parts.items():
        nodes = {node(n or f'{ref}.{p}') for p, n in record['pads'].items()}
        if ref != owner and ref not in found and record['populated'] and {a, b} <= nodes and ref not in graph.devices:
            gap = dict(ref=ref, reason=f'{ref} has no device model: state its kind and value (board.device)')
            found[ref] = settle(dict(what='provider', ref=ref, pin=pin, kind=None), gaps=[gap])
    return [found[ref] for ref in sorted(found, key=_natural)]


def _judge(graph, item, e: Element, want) -> Check:
    device = graph.device(e.ref)[1]
    check = dict(what='provider', ref=e.ref, kind=device.kind if device else None)
    if device is None or device.kind != item['kind'] or e.kind != want:
        return dict(check, status='fail', reason=f'{e.ref} is a {check["kind"] or "part"}, not a {item["kind"]}')
    values = {**device.props, **{k: v for k, v in e.value.items() if v is not None}}
    bounds = {VALUE[item['kind']]: item['value'], **item['props']}
    stated, gaps, wrong = {}, [], []
    for key, (low, high) in bounds.items():
        value = values.get(key)
        if low is None and high is None:
            continue
        if not isinstance(value, (int, float)):
            gaps.append(dict(ref=e.ref, reason=f'{e.ref}: {key} is not stated in its model', state=key))
            continue
        stated[key] = value
        if (low is not None and value < low * (1 - 1e-9)) or (high is not None and value > high * (1 + 1e-9)):
            what = '' if key == VALUE[item['kind']] else f' {key}'
            wrong.append(f'{e.ref}{what} is {si(value, UNIT.get(key, ""))}, needs {_span(low, high, key)}')
    check['values'] = stated
    if wrong:
        return dict(check, status='fail', reason='; '.join(wrong))
    # farads and ohms of a capacitor or resistor come from the part's value (the BOM); anything else from its model
    modelled = sorted(set(stated) - ({'farads', 'ohms'} if item['kind'] != 'link' else set()))
    claims = [graph.claim(e.ref, 'electrical', modelled)] if modelled else []
    return settle(check, [*graph._claims([(e.ref, e.pads)]), *claims], gaps)


def _span(low, high, key):
    unit = UNIT.get(key, '')
    if low is not None and high is not None:
        return f'{si(low, unit)}..{si(high, unit)}'
    return f'{si(low, unit)} or more' if low is not None else f'{si(high, unit)} or less'


def _bank(item, pins, offers) -> Check:
    """each=False: the capacitors that meet the need's properties, summed over the nodes of its pins (shared)."""
    check, low, high = dict(what='bank', ref=item['ref'], need=item['name']), *item['value']
    usable = {o['ref']: o for pin in pins for o in offers[pin] if o['status'] != 'fail' and o['kind'] == 'capacitor'}
    total = sum(o['values'].get('farads', 0.0) for o in usable.values())
    check.update(parts=sorted(usable), farads=total)
    span = _span(low, high, 'farads') if (low, high) != (None, None) else 'any'
    if not usable or (low is not None and total < low * (1 - 1e-9)) or (high is not None and total > high * (1 + 1e-9)):
        found = f'{si(total, "F")} through {", ".join(sorted(usable))}' if usable else 'no capacitor'
        return dict(check, status='fail', reason=f'{item["ref"]} {item["name"]}: {found} to {item["to"]}, needs {span}')
    unverified = [u for o in usable.values() for u in o.get('unverified', ())]
    note = f'{item["ref"]} {item["name"]}: {si(total, "F")} to {item["to"]} through {", ".join(sorted(usable))}'
    return settle(dict(check, status='pass', note=note), gaps=unverified)


def _slot(item, pin, plan, chosen) -> Check:
    """The provider bound to one slot, or a failure naming what was there."""
    check, offers = dict(what='slot', ref=item['ref'], need=item['name'], pin=pin), plan['offers'][pin]
    bound = chosen.get((item['id'], pin))
    if bound is not None:
        main = VALUE[item['kind']]
        values = ', '.join(
            (si(v, UNIT[k]) if k == main else f'{k} {si(v, UNIT.get(k, ""))}')
            for k, v in bound.get('values', {}).items()
        )
        note = f'{pin}: {bound["ref"]}' + (f' ({values})' if values else '')
        return dict(bound, what='slot', need=item['name'], pin=pin, provider=bound['ref'], note=note)
    told = [o['reason'] for o in offers if o['status'] == 'fail'] + [
        f'{o["ref"]} serves another need' for o in offers if o['status'] != 'fail' and exclusive(item)
    ]
    a, b = plan['where'][pin]
    low, high = item['value']
    span = f', {_span(low, high, VALUE[item["kind"]])}' if (low, high) != (None, None) else ''
    own = ' of its own' if exclusive(item) else ''
    said = f'{item["ref"]} {item["name"]}: no {item["kind"]}{own} between {pin} ({a}) and {item["to"]} ({b}){span}'
    return dict(check, status='fail', reason=said + (f': {"; ".join(told)}' if told else ''))


def match(
    slots: Sequence[tuple[Mapping[str, Any], str, Sequence[Check]]],
    rank: Callable[[Mapping[str, Any], str, Check], Any],
) -> dict[tuple[str, str], Check]:
    """{(need id, pin): offer}: at most one slot per provider, as many slots served as possible (augmenting paths),
    each slot trying its offers in `rank` order (lowest first), slots with the fewest offers placed first."""
    owner: dict[str, tuple[str, str]] = {}
    options = {
        (item['id'], pin): sorted(
            (o for o in offers if o['status'] != 'fail'),
            key=lambda o, item=item, pin=pin: (rank(item, pin, o), _natural(o['ref'])),
        )
        for item, pin, offers in slots
    }

    def place(slot, seen):
        for offer in options[slot]:
            if offer['ref'] in seen:
                continue
            seen.add(offer['ref'])
            if offer['ref'] not in owner or place(owner[offer['ref']], seen):
                owner[offer['ref']] = slot
                return True
        return False

    # The most constrained first, so that the slot left without a provider is the one that is short.
    for slot in sorted(options, key=lambda s: len(options[s])):
        place(slot, set())
    return {slot: next(o for o in options[slot] if o['ref'] == ref) for ref, slot in owner.items()}


def assign(
    slots: Sequence[tuple[Mapping[str, Any], str, Sequence[Check]]],
    rank: Callable[[Mapping[str, Any], str, Check], Any],
) -> dict[tuple[str, str], Check]:
    """match() over the slots of exclusive needs; a slot of a need that may share takes its best offer."""
    chosen = match([s for s in slots if exclusive(s[0])], rank)
    for item, pin, offers in (s for s in slots if not exclusive(s[0])):
        usable = sorted(
            (o for o in offers if o['status'] != 'fail'), key=lambda o: (rank(item, pin, o), _natural(o['ref']))
        )
        if usable:
            chosen[(item['id'], pin)] = usable[0]
    return chosen


def _grade(offer):
    """Pass before unverified, and a part without a model (a connector across the rail) last."""
    return 0 if offer['status'] == 'pass' else 2 if offer['kind'] is None else 1


def _natural(text):
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', str(text))]


# ---- Part 4: layout ----


def bind(board: Board, distance: Callable[[str, str], float | None]) -> list[str]:
    """At compile time: pair each slot of a need with within_mm with a provider and declare the pair's
    pin_proximity, circuit:support:REF:NAME@PAD. distance(pin a, pin b) gives nanometres where fixed geometry or a
    cell decides them, else None; a pair the board already relates with its own pin_proximity comes first, then
    the nearest, then reference order. The distance is measured from the need's pad, its `near` pad, or (beside=)
    the pad of another need's provider on the same node. The pairing is stored as item['bound'] ({pin: provider})
    for the netlist row. A need with path_mm or loop_nh is paired the same way and declares, per pair, the routed-copper
    requirements circuit:support:REF:NAME@PAD:path and :loop (check 'routed-path', measured on the saved board by
    pcbdc.sim.extract.support_paths). Returns the ids declared; a slot without a provider declares nothing (its row
    fails)."""
    from pcbdc.circuit.graph import Graph

    items = [item for item in board.intent.get(KEY, ()) if slotted(item) and bound_by_layout(item)]
    if not items:
        return []
    graph = Graph(board.circuit.netlist())
    node = _nodes(graph)
    related = {frozenset((p['a'], p['b'])) for p in board.intent.get('pin_proximity', ())}
    plans = {item['id']: _plan(graph, node, item) for item in items}
    named = {item['id']: item for item in items}

    def pad_on(ref, *pins):
        """REF.PAD of the part's pad on the node of the first of `pins` it touches."""
        pads = sorted(graph.parts[ref]['pads'].items())
        for pin in pins:
            found = next((p for p, n in pads if node(n or f'{ref}.{p}') == node(pin)), None)
            if found:
                return f'{ref}.{found}'
        return None

    def ends(item, pin, ref):
        other = named.get(f'circuit:support:{item["ref"]}:{item.get("beside")}', {}).get('bound') or {}
        anchor = next(iter(other.values()), None)
        near = (anchor and pad_on(anchor, pin)) or item['near'] or pin
        return near, pad_on(ref, near, pin)

    def rank(item, pin, offer):
        a, b = ends(item, pin, offer['ref'])
        mm = distance(a, b)
        return (frozenset((a, b)) not in related, mm if mm is not None else math.inf, _grade(offer))

    chosen = assign(
        [(item, pin, plans[item['id']]['offers'][pin]) for item in items for pin in plans[item['id']]['slots']], rank
    )
    for item in items:
        pins = plans[item['id']]['slots']
        item['bound'] = {pin: chosen[(item['id'], pin)]['ref'] for pin in pins if (item['id'], pin) in chosen}
    declared = []
    for item in items:
        for pin, ref in item['bound'].items():
            rid = f'{item["id"]}@{pin.rpartition(".")[2]}'
            declared += _routed(board, item, rid, pin, ref)
            a, b = ends(item, pin, ref)
            if not item.get('within_mm') or frozenset((a, b)) in related:
                continue
            board.pin_proximity(
                rid,
                a,
                b,
                maximum_mm=item['within_mm'],
                target_mm=min(1.0, item['within_mm']),
                cls=LEVELS[item['level']],
                reason=f'{item["ref"]} {item["name"]}: {ref} within {item["within_mm"]:g} mm ({item["source"]})',
            )
            declared.append(rid)
    return declared


def bound_by_layout(item: Mapping[str, Any]) -> bool:
    """A need whose slots the layout pairs with providers: it states a distance or a limit on the routed copper."""
    return bool(item.get('within_mm')) or 'path_mm' in item or 'loop_nh' in item


ROUTED = dict(path_mm='path', loop_nh='loop')  # the limit, the suffix of its row id


def _routed(board, item, rid, pin, ref):
    """Declare the routed-copper requirements of one bound pair: rid:path and rid:loop, as the need states them."""
    words = dict(
        path_mm=lambda v: f'the copper from {pin} to {ref}' + (f' and on to {item["to"]}' if item['what'] == 'series'
                                                              else '') + f' at most {v:g} mm long',
        loop_nh=lambda v: f'the loop from {pin} through {ref} back to {item.get("returns")} at most {v:g} nH',
    )  # fmt: skip
    found = []
    for key, suffix in ROUTED.items():
        if key in item:
            text = f'{item["ref"]} {item["name"]}: {words[key](item[key])} ({item["source"]})'
            board.requirement(f'{rid}:{suffix}', LEVELS[item['level']], text, check='routed-path')
            found.append(f'{rid}:{suffix}')
    return found
