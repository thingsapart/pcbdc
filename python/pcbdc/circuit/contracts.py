# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Contracts: what a circuit must do, as registered functions over the primitives of the graph, and the row
every circuit check reports.

A contract is a function `(graph, p) -> [checks]` registered with its parameters. p holds what the board declared,
expected nets among them; the body asks the graph where the roles of the device are and what conducts. It never
reads a device's own connections to learn what was expected.

    @contract('pull', family='passive', params=dict(pin=PIN, to=NET, min_ohm=optional(VALUE), max_ohm=optional(VALUE)))
    def pull(graph, p):
        end = graph.pin(p.pin)
        return [end, graph.resistance(end['node'], p.to, min_ohm=p.min_ohm, max_ohm=p.max_ohm)] if 'node' in end else [end]

A board declares it with `board.expect.pull('U2.en', to=n['GND'], max_ohm=10e3)` and gets one row,
`circuit:pull:U2.en`. row() builds every row of the package, {id, status, reason, evidence}, from its checks: the
status is the worst check (fail outranks unverified outranks pass), the reason says what fails in words or, for an
unverified row, what to supply or review, and the evidence holds the checks, the parts they name and the part data
they rest on. close() adds what only all rows together can say: the baseline row circuit:part-evidence with every
gap in part data.

Parts
  1. Rows: row, origin, fitted_part, gaps, close, and the evaluator of declared contracts
  2. Reasons: how failing and unverified checks are said
  3. Checks that contract bodies share: is_kind, missing, judge, port_limit, bounded
  4. Basic: path, no_path, pin_on, not_fitted, part_evidence
  5. Passive: pull, series_element, divider
  6. Power: ideal_diode, supply_or, flyback, clamp_rating, feedback_voltage, decoupled
  7. Logic: levels, i2c_bus, level_shifter, termination
  8. Switching: open_drain_pulldown, low_side_switch, high_side_switch, bidirectional_isolation
  9. Protection: reverse_polarity, diode_orientation, clamp
  10. Timing: rc_time, crystal_load
  11. Access: test_access
  12. Supply integrity: pin_pool, population_pin_on, linear_supply_range, switching_supply_range
  13. Charging: charge_limits
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pcbdc.circuit.devices import CLAIMS, review
from pcbdc.circuit.graph import describe, pads_text, placed, settle, si, worst
from pcbdc.circuit.spec import (
    BASELINE,
    CONTRACTS,
    NET,
    PIN,
    REF,
    RETURN,
    SUPPLY,
    VALUE,
    contract,
    evaluator,
    many,
    one_of,
    optional,
)

if TYPE_CHECKING:
    from pcbdc.board import PinRef, Report
    from pcbdc.circuit.graph import Check, Graph


# ---- Part 1: rows ----


def row(graph: Graph, id: str, checks: Iterable[Check], **evidence: Any) -> Report:
    """The row {id, status, reason, evidence} of one circuit check from the checks it consists of. status: the
    worst check. reason: what fails, in words; for an unverified row, what to supply or review. evidence:
    origin(graph) (board, variant, netlist stage and sha256), the keywords given (contracts: contract, family,
    source, expected), devices {ref: fitted_part()} of every part the checks name, the checks as they are and
    the unverified items behind them. Contracts, modes, clearances and systems report through it."""
    leaves = _leaves(checks)
    status = worst(leaves)
    parts = dict.fromkeys(part for name in _named(checks) for part in [graph.device(name)[0]] if part in graph.parts)
    unverified = {(u.get('ref'), u.get('claim'), u['reason']): u for c in leaves for u in c.get('unverified', ())}
    return dict(
        id=id,
        status=status,
        reason=_reason(graph, leaves, status),
        evidence=dict(
            origin(graph),
            **evidence,
            devices={ref: fitted_part(graph, ref) for ref in parts},
            checks=checks,
            unverified=list(unverified.values()),
        ),
    )


def origin(graph: Graph) -> Report:
    """The wiring a graph's rows rest on: {board, variant, netlist: {stage, sha256}} of one board; for a system
    the same per instance path, under 'instances'."""

    def one(netlist):
        return dict(
            board=netlist.board, variant=netlist.variant, netlist=dict(stage=netlist.stage, sha256=netlist.sha256)
        )

    return (
        one(graph.netlist)
        if list(graph.netlists) == ['']
        else dict(instances={path: one(netlist) for path, netlist in graph.netlists.items()})
    )


def fitted_part(graph: Graph, ref: str) -> Report:
    """What is fitted at a reference and what its model rests on: {value, fitted, model: {kind, mpn, source,
    reviewed} or None, claims: {claim: 'verified' or why not}}. The claims are whole claims: a row that uses
    verified pads only passes beside a pad map with open pads."""
    part, device = graph.parts[ref], graph.devices.get(ref)
    evidence = device and device.evidence
    entry = evidence and ((part['fitted'] and evidence.entry(part['fitted'])) or evidence)
    model = device and dict(
        kind=device.kind, **(dict(mpn=entry.mpn, source=entry.source, reviewed=entry.reviewed) if entry else {})
    )
    states = {name: graph.claim(ref, name) for name in CLAIMS} if device else {}
    return dict(
        value=part['value'],
        fitted=part['fitted'],
        model=model,
        claims={name: 'verified' if c['status'] == 'verified' else c['reason'] for name, c in states.items()},
    )


def gaps(rows: Iterable[Report]) -> list[Report]:
    """Unverified part data behind rows, once per gap: [{ref, claim, reason, affects: [row ids]}]. One sentence
    that several claims share (another part fitted) is one gap; claim then names them all, joined."""
    found = {}
    for r in rows:
        for u in r['evidence'].get('unverified', ()) if r['id'] != BASELINE else ():
            if u.get('ref'):
                claims, ids = found.setdefault((u['ref'], u['reason']), ({}, {}))
                claims[u.get('claim')], ids[r['id']] = None, None
    return [
        dict(ref=ref, claim=', '.join(c for c in claims if c) or None, reason=reason, affects=list(ids))
        for (ref, reason), (claims, ids) in found.items()
    ]


def close(graph: Graph, rows: list[Report], intent: Mapping[str, Any]) -> list[Report]:
    """What only the rows of one evaluation together can say: a part_evidence row names the rows its part's
    gaps affect, and a board that registered the baseline requirement (Spec.declare does) gets its row,
    circuit:part-evidence, with every gap."""
    for r in rows:
        if r['evidence'].get('contract') == 'part_evidence':
            ref = r['evidence']['expected']['part']
            affects = [
                o['id']
                for o in rows
                if o is not r and any(u.get('ref') == ref for u in o['evidence'].get('unverified', ()))
            ]
            if affects:
                r['reason'] += ' Affects: ' + ', '.join(affects)
                r['evidence']['affects'] = affects
    if rows and any(q['id'] == BASELINE for q in intent.get('requirements', ())):
        found = gaps(rows)
        said = '; '.join(f'{g["reason"]} (affects {", ".join(g["affects"])})' for g in found)
        rows.append(
            dict(
                id=BASELINE,
                status='unverified' if found else 'pass',
                reason=said or 'No circuit check rests on unverified part data',
                evidence=dict(origin(graph), gaps=found),
            )
        )
    return rows


@evaluator('circuit_contracts')
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per declared contract {id, contract, params, source}. A contract this pcbdc does not know is an
    unverified row, never a silent pass."""
    rows = []
    for item in items:
        contract = CONTRACTS.get(item['contract'])
        if contract is None:
            unknown = dict(
                what='contract',
                status='unverified',
                reason=f'Contract {item["contract"]} is not registered in this PCBDC',
            )
            rows.append(
                row(
                    graph,
                    item['id'],
                    [unknown],
                    contract=item['contract'],
                    source=item['source'],
                    expected=item['params'],
                )
            )
            continue
        params = {**{name: param.default for name, param in contract.params.items()}, **item['params']}
        rows.append(
            row(
                graph,
                item['id'],
                contract.check(graph, SimpleNamespace(**params)),
                contract=contract.name,
                family=contract.family,
                source=item['source'],
                expected=item['params'],
            )
        )
    return rows


# ---- Part 2: reasons: how failing and unverified checks are said ----


def _leaves(checks):
    """Checks one by one: a cut is its conducts and its blocks."""
    return [leaf for c in checks for leaf in ((c['conducts'], c['blocks']) if c['what'] == 'cut' else (c,))]


def _named(value):
    """The references checks name: their own, those on their paths, in their networks and behind their gaps."""
    if isinstance(value, dict):
        yield from ([value['ref']] if isinstance(value.get('ref'), str) else ())
        yield from (name for key in ('parts', 'refs') for name in value.get(key) or ())
        value = list(value.values())
    for item in value if isinstance(value, (list, tuple)) else ():
        yield from _named(item)


def leak(check: Check) -> str:
    """A failed blocks check in a contract's words: which way current still gets, in which state of the
    switches, and through which body diode when that is all there is on the way."""
    path, states = check.get('path'), check.get('states') or {}
    if not path:
        return check['reason']
    end = path[-1]['node_out']
    start = check['a'] if end == check['b'] else check['b']
    if len(states) == 2 and len(set(states.values())) == 1:
        stated = f'With both {next(iter(states.values()))}, '
    else:
        stated = 'With ' + ', '.join(f'{ref} {state}' for ref, state in states.items()) + ', ' if states else ''
    if len(path) == 1 and 'body' in path[0]['tags']:
        step = path[0]
        return (
            f'{stated}{start} still conducts to {end} through the body diode '
            f'({step["ref"]} pad {step["pad_in"]} -> pad {step["pad_out"]})'
        )
    besides = f' besides {", ".join(check["avoid"])}' if check.get('avoid') else ''
    return f'{stated}{start} conducts to {end}{besides}: {describe(path)}'


def _failures(leaves):
    """The failing checks as sentences. Two roles of one device found on each other's net are one sentence
    (exchanged); a path that must not exist is said with the direction that still holds."""
    failing, said, used = [c for c in leaves if c['status'] == 'fail'], [], set()
    for i, c in enumerate(failing):
        if i in used:
            continue
        twin = next(
            (
                j
                for j, d in enumerate(failing)
                if j > i
                and j not in used
                and c['what'] == d['what'] == 'on_net'
                and d['ref'] == c['ref']
                and c.get('found_on_expected') == d['role']
                and d.get('found_on_expected') == c['role']
            ),
            None,
        )
        if twin is not None:
            used.add(twin)
            said.append(
                f'{placed(c)}; {placed(failing[twin], ref=False)}: {c["word"]} and {failing[twin]["word"]} are exchanged'
            )
        elif c['what'] == 'blocks':
            said.append(leak(c))
            query = [c.get(key) for key in ('states', 'through', 'avoid')]
            if any(
                d['what'] == 'blocks'
                and d['status'] != 'fail'
                and (d['a'], d['b']) == (c['b'], c['a'])
                and [d.get(key) for key in ('states', 'through', 'avoid')] == query
                for d in leaves
            ):
                said.append(f'Direction {c["b"]} to {c["a"]} is blocked')
        else:
            said.append(c['reason'])
    return said


def _advice(graph, check, gap):
    """One unverified item as a sentence that says what to supply or review. A gap in part data that is not a
    claim says it already, or names under `state` the property to state; a missing model is asked for in the
    kinds the contract accepts (`kinds` of the gap)."""
    ref, reason = gap.get('ref'), gap['reason']
    part, device = graph.parts.get(ref), graph.devices.get(ref)
    if check['what'] == 'evidence':  # the check states the whole review state
        return check['reason']
    if part is None or 'claim' not in gap:
        return f'{reason}: state {gap["state"]}= in its device model' if gap.get('state') else reason
    if device is None:
        if check['what'] == 'blocks' and not check.get('through'):
            return (
                f'{ref} is unmodelled and touches both sides ({check["a"]}, {check["b"]}): model it '
                f"(board.device('{ref}', ic(...))) or name it in avoid="
            )
        first, *rest = [f'{kind}(...)' for kind in gap.get('kinds', ())] or ['...']
        return f"{ref} has no device model: declare board.device('{ref}', {first})" + (
            f' (or {", ".join(rest)})' if rest else ''
        )
    if not (part['fitted'] and (part['fitted'].get('mpn') or part['fitted'].get('lcsc'))):
        return f"{reason}: state it with board.sourcing('{ref}', manufacturer=..., mpn=...)"
    if device.evidence is None:
        return f'{reason}: give the device evidence=Evidence(...) for the part fitted'
    if device.evidence.entry(part['fitted']) is None:
        return f'{reason}, or claim the model for the fitted part with evidence.also(...)'
    return reason


def _reason(graph, leaves, status):
    if status == 'pass':
        return ' '.join(c['note'] for c in leaves if c.get('note')) or (
            f'{len(leaves)} checks hold' if len(leaves) > 1 else 'The check holds'
        )
    if status == 'fail':
        said = _failures(leaves)
    else:
        first = {}
        for c in leaves:
            for u in c.get('unverified') or ([c] if c['status'] == 'unverified' else ()):
                first.setdefault((u.get('ref'), u['reason']), (c, u))
        said = [_advice(graph, c, u) for c, u in first.values()]
    return '. '.join(dict.fromkeys(_sentence(graph, text) for text in said)) + '.'


def _sentence(graph, text):
    """A capital for a sentence that starts with a plain lower-case word; one that starts with a name (a net, a
    part, a pin REF.ROLE, an instance path A/main/J1) stays as it is."""
    word = text.split(' ', 1)[0].rstrip(':,')
    plain = text[:1].islower() and not set(word) & set('/.') and word not in graph.nodes and word not in graph.parts
    return (text[:1].upper() + text[1:] if plain else text).rstrip('.')


# ---- Part 3: checks that contract bodies share ----


def is_kind(graph: Graph, ref: str, *kinds: str) -> Check:
    """The device model at ref is of one of the kinds (a part fact against the contract; `found` is the kind).
    A fitted part without a model is unverified and the row says which device to declare; a body goes on to
    roles only when this passes."""
    part, device = graph.device(ref)
    check, record = dict(what='kind', ref=ref, expected=list(kinds)), graph.parts.get(part)
    if record is None or not record['populated']:
        return dict(check, status='fail', reason=f'{ref} is not {"fitted" if record else "a part of the board"}')
    if device is None:
        return dict(
            check,
            status='unverified',
            reason=f'{ref} has no device model',
            unverified=[dict(graph.claim(ref), kinds=list(kinds))],
        )
    if device.kind not in kinds:
        return dict(
            check,
            found=device.kind,
            status='fail',
            reason=f'{ref} is modelled as {device.kind}; the contract needs {" or ".join(kinds)}',
        )
    return dict(check, found=device.kind, status='pass')


def missing(check: Check, *gaps: tuple[str, str]) -> Check:
    """The check is unverified for want of part data. gaps: (ref, reason) pairs; each reason names the part,
    what is not stated and how to state it, and the gap is listed under that part (circuit:part-evidence)."""
    return dict(
        check,
        status='unverified',
        reason='; '.join(reason for _, reason in gaps),
        unverified=[dict(ref=ref, reason=reason) for ref, reason in gaps],
    )


def judge(graph: Graph, check: Check, ok: bool, uses: Mapping[str, Iterable[str]], reason: str) -> Check:
    """A comparison of part data as a check: fail with `reason` when it does not hold, whatever the evidence;
    else pass, or unverified where the electrical claim behind a property it used is not verified for the part
    fitted. uses: {ref: property names}."""
    if not ok:
        return dict(check, status='fail', reason=reason)
    return settle(check, [graph.claim(ref, 'electrical', names) for ref, names in uses.items()])


def port_limit(graph: Graph, pin: PinRef, name: str) -> tuple[Any, tuple[str, str]]:
    """(value, the gap (ref, reason) where it is missing) of one limit of the ic port REF.PORT."""
    ref, _, role = pin.rpartition('.')
    device = graph.device(ref)[1]
    value = ((device.props.get('ports') or {}).get(role) or {}).get(name) if device else None
    return value, (
        graph.device(ref)[0],
        f'{pin}: {name} is not stated: give the port {name}= in the device model of {ref} '
        f'(ic(dict({role}=port(..., {name}=...))))',
    )


def bounded(
    check: Check, seconds: float, *, said: str, remedy: str, min_s: float | None = None, max_s: float | None = None
) -> Check:
    """A time as a check: fail outside min_s..max_s seconds, said as '<said>, more than <max_s>: <remedy>'."""
    low = min_s is not None and seconds < min_s
    check = dict(check, seconds=float(f'{seconds:.6g}'), value=si(seconds, 's'))
    if low or (max_s is not None and seconds > max_s):
        return dict(
            check,
            status='fail',
            reason=f'{said}, {"less than " + si(min_s, "s") if low else "more than " + si(max_s, "s")}: {remedy}',
        )
    return dict(check, status='pass')


# ---- Part 4: basic ----
# The bare primitives and the claim status as contracts, for cases no named contract covers.

_QUERY = dict(
    a=NET,
    b=NET,
    on=optional(many(REF), ()),
    off=optional(many(REF), ()),
    through=optional(many(REF), ()),
    avoid=optional(many(REF), ()),
    directed=optional(VALUE, True),
)


def _states(p):
    return {**{ref: 'on' for ref in p.on}, **{ref: 'off' for ref in p.off}} or None


@contract(
    'path', family='basic', subject=('a', 'b'), params=dict(_QUERY, only=optional(many(REF)), max_ohm=optional(VALUE))
)
def path(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Current gets from net a to net b (Graph.conducts): with the parts under on= and off= in that state,
    through= these parts in order, only= through nothing else, avoid= not through these, within max_ohm."""
    return [
        graph.conducts(
            p.a,
            p.b,
            states=_states(p),
            through=p.through or None,
            only=p.only,
            avoid=p.avoid,
            directed=p.directed,
            max_ohm=p.max_ohm,
        )
    ]


@contract(
    'no_path',
    family='basic',
    subject=('a', 'b'),
    params=dict(_QUERY, breakdown=optional(VALUE, False), via_rails=optional(VALUE, False, quiet=True)),
)
def no_path(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """No current can get from net a to net b (Graph.blocks); breakdown=True: nor through a diode in reverse;
    via_rails=True: nor across other supply rails (back-feed through the rails between a and b)."""
    return [
        graph.blocks(
            p.a,
            p.b,
            states=_states(p),
            through=p.through or None,
            avoid=p.avoid,
            directed=p.directed,
            breakdown=p.breakdown,
            via_rails=p.via_rails,
        )
    ]


@contract('pin_on', family='basic', params=dict(pin=PIN, net=optional(NET)))
def pin_on(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The role REF.ROLE (or the pad REF.PAD) is on the net; net=None: it is left unconnected."""
    ref, _, role = p.pin.rpartition('.')
    return [graph.on_net(ref, role, p.net)]


@contract('not_fitted', family='basic', params=dict(part=REF, variants=optional(many(VALUE), ())))
def not_fitted(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The part is not fitted: unpopulated in the variant under evaluation, or DNP. variants=: it has to hold in
    these population variants only (a link that only a service assembly fits)."""
    variant = graph.netlists[p.part.rpartition('/')[0]].variant
    if p.variants and variant not in p.variants:
        return [dict(what='unfitted', ref=p.part, status='pass', skipped=f'not asked of variant {variant}')]
    return [graph.unfitted(p.part)]


@contract(
    'part_evidence',
    family='basic',
    cls='unknown',
    params=dict(part=REF, claims=optional(many(one_of(*CLAIMS)), list(CLAIMS))),
)
def part_evidence(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The named claims of the part's device model are verified for the part fitted. Unverified: the row states
    the whole review state (devices.review), and contracts.close adds the rows the part's gaps affect."""
    part, device = graph.device(p.part)
    check, record = dict(what='evidence', ref=p.part, claims=list(p.claims)), graph.parts.get(part)
    if record is None or not record['populated']:
        return [dict(check, status='fail', reason=f'{p.part} is not {"fitted" if record else "a part of the board"}')]
    gaps = [c for c in (graph.claim(p.part, name) for name in p.claims) if c['status'] != 'verified']
    if not gaps:
        return [dict(check, status='pass')]
    return [dict(check, status='unverified', reason=review(part, device, record['fitted']), unverified=gaps)]


# ---- Part 5: passive ----
# Contracts on resistor networks: pulls, series elements and dividers.


@contract('pull', family='passive', params=dict(pin=PIN, to=NET, min_ohm=optional(VALUE), max_ohm=optional(VALUE)))
def pull(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A resistor network joins the pin to `to`, with a resistance within min_ohm..max_ohm."""
    end = graph.pin(p.pin)
    return [end, graph.resistance(end['node'], p.to, min_ohm=p.min_ohm, max_ohm=p.max_ohm)] if 'node' in end else [end]


@contract(
    'series_element',
    family='passive',
    subject='through',
    params=dict(
        a=PIN, b=PIN, through=many(REF), min_ohm=optional(VALUE), max_ohm=optional(VALUE), avoid=optional(many(REF), ())
    ),
)
def series_element(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Current gets from pin a to pin b through the named parts, in this order and through nothing else; with
    bounds, the resistance between the two pins is within them. avoid=: the parts of a declared second path."""
    ends = [graph.pin(p.a), graph.pin(p.b)]
    if not all('node' in end for end in ends):
        return ends
    a, b = (end['node'] for end in ends)
    checks = [
        *ends,
        graph.conducts(a, b, through=p.through, only=p.through),
        graph.blocks(a, b, avoid=(*p.through, *p.avoid)),
    ]
    if p.min_ohm is not None or p.max_ohm is not None:
        checks.append(graph.resistance(a, b, min_ohm=p.min_ohm, max_ohm=p.max_ohm))
    return checks


@contract(
    'divider',
    family='passive',
    subject='tap',
    params=dict(top=NET, tap=NET, bottom=NET, ratio=VALUE, tolerance=optional(VALUE, 0.01)),
)
def divider(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The resistance from tap to bottom, over that from top through tap to bottom, is `ratio` within the
    relative tolerance."""
    upper, lower = graph.resistance(p.top, p.tap), graph.resistance(p.tap, p.bottom)
    checks = [upper, lower]
    if 'ohms' in upper and 'ohms' in lower and upper['ohms'] + lower['ohms']:
        value = lower['ohms'] / (upper['ohms'] + lower['ohms'])
        ok = abs(value - p.ratio) <= p.tolerance * p.ratio
        checks.append(
            dict(
                what='ratio',
                value=float(f'{value:.6g}'),
                expected=p.ratio,
                tolerance=p.tolerance,
                status='pass' if ok else 'fail',
                **(
                    {}
                    if ok
                    else {
                        'reason': f'{p.tap} is at {value:.4g} of {p.top} over {p.bottom} '
                        f'({", ".join(upper["parts"])} over {", ".join(lower["parts"])}), '
                        f'expected {p.ratio:g} within {p.tolerance:.1%}'
                    }
                ),
            )
        )
    return checks


# ---- Part 6: power ----
# Supply contracts: OR-ed sources, flyback and clamp ratings, a regulator's feedback divider and decoupling.

_FORWARD = dict(
    diode=('a', 'k'), pmos=('d', 's'), nmos=('s', 'd')
)  # the roles current enters and leaves by; a FET: along its body diode


def _forward(graph, dev, source, output, control=None):
    """One diode, or one FET along its body diode, from `source` to `output`: current gets forward through it
    alone with the FET off, and nothing gets back through it."""
    kind = is_kind(graph, dev, *_FORWARD)
    if kind['status'] != 'pass':
        return [kind]
    entry, exit_ = _FORWARD[kind['found']]
    gate = [graph.on_net(dev, 'g', control)] if control is not None and kind['found'] != 'diode' else []
    return [
        kind,
        graph.on_net(dev, entry, source),
        graph.on_net(dev, exit_, output),
        *gate,
        graph.conducts(source, output, states={dev: 'off'}, only=dev),
        graph.blocks(output, source, states={dev: 'off'}, through=dev),
    ]


@contract('ideal_diode', family='switching', params=dict(device=REF, input=NET, output=NET, control=optional(NET)))
def ideal_diode(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A diode (anode on input, cathode on output) or a FET whose body diode points from input to output (p-channel:
    drain on input; n-channel: source on input) with its gate on `control`: off, current gets from input to
    output through the device alone and nothing gets back from output to input through it."""
    return _forward(graph, p.device, p.input, p.output, p.control)


@contract(
    'supply_or',
    family='switching',
    subject='output',
    params=dict(sources=many(NET), devices=many(REF), output=NET, avoid=optional(many(REF), ())),
)
def supply_or(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Each source reaches `output` through its own device (the n-th device belongs to the n-th source), as
    ideal_diode states it; with every device off, no source conducts to another on the whole graph, except
    through the parts of a declared path (avoid=)."""
    if len(p.sources) != len(p.devices) or len(p.sources) < 2:
        return [
            dict(
                what='kind',
                expected=list(_FORWARD),
                status='fail',
                reason='the contract takes two or more sources and one device for each',
            )
        ]
    off = {dev: 'off' for dev in p.devices}
    return [
        *(check for source, dev in zip(p.sources, p.devices) for check in _forward(graph, dev, source, p.output)),
        *(graph.blocks(a, b, states=off, avoid=p.avoid) for a in p.sources for b in p.sources if a != b),
    ]


@contract('flyback', family='protection', params=dict(device=REF, load=many(PIN), supply=NET, switched=NET))
def flyback(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A diode across an inductive load: cathode on `supply`, anode on `switched` (the end a transistor opens),
    one of the load pads named (load=('K1.1', 'K1.2')) on each of the two nets, and current gets from
    `switched` to `supply` through the diode alone."""
    kind = is_kind(graph, p.device, 'diode')
    if kind['status'] != 'pass':
        return [kind]
    pads = {}
    for pin in p.load:
        pads.setdefault(pin.rpartition('.')[0], []).append(pin.rpartition('.')[2])
    return [
        kind,
        graph.on_net(p.device, 'k', p.supply),
        graph.on_net(p.device, 'a', p.switched),
        *(graph.among(ref, roles, net) for ref, roles in pads.items() for net in (p.supply, p.switched)),
        graph.conducts(p.switched, p.supply, only=p.device),
    ]


@contract(
    'clamp_rating',
    family='protection',
    params=dict(device=REF, line=NET, v_max=VALUE, protects=optional(many(PIN), ())),
)
def clamp_rating(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The clamp diode has a pad on `line`; its stand-off voltage v_r is at least v_max, the highest voltage the
    line carries in operation; and its clamping voltage v_clamp is at most the absolute maximum (abs_max) of
    every port named in protects=."""
    dev, kind = p.device, is_kind(graph, p.device, 'diode')
    if kind['status'] != 'pass':
        return [kind]
    props = graph.device(dev)[1].props
    standoff, clamps = dict(what='standoff', ref=dev, v_max=p.v_max), props.get('v_clamp')
    checks = [kind, graph.among(dev, ('a', 'k'), p.line)]
    if props.get('v_r') is None:
        checks.append(
            missing(
                standoff,
                (dev, f'{dev}: the stand-off voltage is not stated: give v_r= in its device model (tvs(..., v_r=...))'),
            )
        )
    else:
        checks.append(
            judge(
                graph,
                dict(standoff, v_r=props['v_r']),
                props['v_r'] >= p.v_max,
                {dev: ('v_r',)},
                reason=(
                    f'{dev} stands off {props["v_r"]:g} V and {p.line} carries up to {p.v_max:g} V: it conducts in operation; '
                    f'fit a part with a stand-off voltage of at least {p.v_max:g} V'
                ),
            )
        )
    for pin in p.protects:
        limit, absent = port_limit(graph, pin, 'abs_max')
        check = dict(what='clamps', ref=dev, protects=pin)
        gaps = [
            *(
                []
                if clamps is not None
                else [
                    (
                        dev,
                        f'{dev}: the clamping voltage is not stated: give v_clamp= in its device model (tvs(..., v_clamp=...))',
                    )
                ]
            ),
            *([] if limit is not None else [absent]),
        ]
        checks.append(
            missing(check, *gaps)
            if gaps
            else judge(
                graph,
                dict(check, v_clamp=clamps, abs_max=limit),
                clamps <= limit,
                {dev: ('v_clamp',), pin.rpartition('.')[0]: ('abs_max',)},
                reason=(
                    f'{dev} lets {p.line} reach {clamps:g} V, above the absolute maximum of {pin} ({limit:g} V): fit a part that clamps below {limit:g} V'
                ),
            )
        )
    return checks


@contract(
    'feedback_voltage',
    family='passive',
    params=dict(device=REF, output=NET, return_net=RETURN, volts=VALUE, tolerance=optional(VALUE, 0.02)),
)
def feedback_voltage(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The regulator's feedback port sits on the tap of a resistor divider from `output` to `return_net`, and its
    reference times (1 + upper / lower) is `volts` within the relative tolerance."""
    dev, kind = p.device, is_kind(graph, p.device, 'regulator')
    if kind['status'] != 'pass':
        return [kind]
    props = graph.device(dev)[1].props
    tap = graph.terminal(dev, props['feedback'])
    if 'node' not in tap:
        return [kind, tap]
    upper, lower = graph.resistance(p.output, tap['node']), graph.resistance(tap['node'], p.return_net)
    checks, check = [kind, tap, upper, lower], dict(what='regulates', ref=dev, expected=p.volts, tolerance=p.tolerance)
    if upper.get('ohms') is None or not lower.get('ohms'):
        return checks
    if props.get('vref') is None:
        return [
            *checks,
            missing(
                check,
                (
                    dev,
                    f'{dev}: the reference voltage is not stated: give vref= in its device model (regulator(..., vref=...))',
                ),
            ),
        ]
    value = props['vref'] * (1 + upper['ohms'] / lower['ohms'])
    return [
        *checks,
        judge(
            graph,
            dict(check, vref=props['vref'], value=float(f'{value:.6g}')),
            abs(value - p.volts) <= p.tolerance * p.volts,
            {dev: ('vref',)},
            reason=(
                f'{dev} regulates {p.output} to {value:.4g} V, expected {p.volts:g} V within {p.tolerance:.0%}: its {props["feedback"]} ({pads_text(tap["pads"])}) '
                f'holds {props["vref"]:g} V on {", ".join(upper["parts"]) or "no resistor"} ({si(upper["ohms"], "ohm")}) over {", ".join(lower["parts"])} '
                f'({si(lower["ohms"], "ohm")}); for {p.volts:g} V the upper resistance is {si(lower["ohms"] * (p.volts / props["vref"] - 1), "ohm")}'
            ),
        ),
    ]


@contract('decoupled', family='power', params=dict(device=REF, min_farads=optional(VALUE), max_farads=optional(VALUE)))
def decoupled(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Every supply port of the ic, regulator, linear or switching supply or charger has capacitors, within min_farads..max_farads in sum, directly
    between the net of that port's pads and the net of a ground port of the same device: a capacitor from the
    rail to another ground, or on the rail elsewhere, does not count. The check gives their count and values.
    Distance stays Board.decouple."""
    dev, kind = p.device, is_kind(graph, p.device, 'ic', 'regulator', 'linear_supply')
    model = graph.device(dev)[1]
    if model is not None and model.kind in ('switching_supply', 'charger'):  # accepted too; named only when fitted
        kind = is_kind(graph, dev, model.kind)
    if kind['status'] != 'pass':
        return [kind]
    ends = {
        character: [
            graph.terminal(dev, name)
            for name, port in graph.device(dev)[1].props['ports'].items()
            if port['character'] == character
        ]
        for character in ('supply', 'ground')
    }
    if not ends['supply'] or not ends['ground']:
        return [
            kind,
            missing(
                dict(what='decoupled', ref=dev),
                (
                    graph.device(dev)[0],
                    f'{dev}: its device model names no supply port and ground port: '
                    "give them as port(pads, 'supply') and port(pads, 'ground')",
                ),
            ),
        ]
    checks = [kind, *ends['ground']]
    grounds = list(dict.fromkeys(end['net'] for end in ends['ground'] if end.get('net')))
    wanted = f' of at least {si(p.min_farads, "F")}' if p.min_farads else ''
    for end in ends['supply']:
        checks.append(end)
        if 'node' not in end or end['status'] == 'fail':
            continue
        check = dict(what='capacitance', ref=dev, role=end['role'], a=end['net'], count=0)
        if not end['net'] or not grounds or end['net'] in grounds:
            where = (
                (f'it is on {end["net"]}, a ground of {dev}' if end['net'] else 'it is not connected')
                if grounds
                else f'{dev} has no ground port on a net'
            )
            checks.append(
                dict(
                    check,
                    status='fail',
                    reason=f'{dev} {end["role"]} ({pads_text(end["pads"])}) is not decoupled: {where}',
                )
            )
            continue
        found = [
            graph.capacitance(end['net'], ground, min_farads=p.min_farads, max_farads=p.max_farads)
            for ground in grounds
        ]
        held = next((c for c in found if c['status'] != 'fail'), found[0])
        if held['status'] != 'fail':
            values = ', '.join(
                f'{ref} {si(farads, "F")}' if farads is not None else ref for ref, farads in held['values'].items()
            )
            checks.append(
                dict(
                    held,
                    ref=dev,
                    role=end['role'],
                    count=len(held['values']),
                    note=f'{dev} {end["role"]}: {len(held["values"])} capacitor{"s" if len(held["values"]) > 1 else ""} to {held["b"]} ({values}).',
                )
            )
            continue
        elsewhere = sorted(
            {
                f'{e.ref} to {e.b if e.a == end["net"] else e.a}'
                for e in graph.elements
                if e.kind == 'C'
                and end['net'] in (e.a, e.b)
                and {e.a, e.b} - {end['net']}
                and not {e.a, e.b} & set(grounds)
            }
        )
        said = (
            f'; {", ".join(elsewhere)} {"is" if len(elsewhere) == 1 else "are"} not to its ground {", ".join(grounds)}'
            if elsewhere
            else ''
        )
        checks.append(
            dict(
                held,
                ref=dev,
                role=end['role'],
                count=len(held.get('values', ())),
                reason=(
                    f'{dev} {end["role"]} ({pads_text(end["pads"])}) is not decoupled: {held["reason"]}{said}; fit a capacitor{wanted} between them'
                ),
            )
        )
    return checks


# ---- Part 7: logic ----
# Logic contracts from static port limits: levels between the ports on a net, an I2C bus, a single-FET level
# shifter and series termination. Port limits are volts at the pad: voh, vol as (volts, at amps) or volts, vih,
# vil and abs_max as volts.

_DRIVES, _RECEIVES, _PASSIVE = (
    ('push_pull', 'tristate', 'open_drain'),
    ('input', 'tristate'),
    ('supply', 'ground', 'nc', 'contact'),
)


def _ports(graph, net):
    """([(terminal check, pin, limits)] of the ic ports on a net, [checks for what is not known about the net]):
    a fitted part with a pad there and no device model may be a port nobody described."""
    found = [
        (graph.terminal(ref, role), f'{ref}.{role}', limits)
        for ref, role, limits in graph.ports_on(net)
        if limits['character'] not in _PASSIVE
    ]
    blind = sorted({ref for ref, _ in graph.pads_on(net) if ref not in graph.devices})
    return found, [
        missing(
            dict(what='ports', net=net, refs=blind),
            *(
                (
                    ref,
                    f"{ref} has a pad on {net} and no device model: declare board.device('{ref}', ic(...)) with the limits of that port",
                )
                for ref in blind
            ),
        )
    ] if blind else []


def _volts(value):
    return value[0] if isinstance(value, (list, tuple)) else value


def _pin_text(end, pin):
    return f'{pin} ({pads_text(end["pads"])})'


def _tolerates(graph, end, pin, limits, net, volts, remedy):
    """The port's absolute maximum is at least the highest voltage the net carries."""
    check = dict(what='tolerates', ref=pin.rpartition('.')[0], port=pin, net=net, volts=volts)
    if limits.get('abs_max') is None:
        return missing(check, port_limit(graph, pin, 'abs_max')[1])
    return judge(
        graph,
        dict(check, abs_max=limits['abs_max']),
        volts <= limits['abs_max'],
        {check['ref']: ('abs_max',)},
        reason=(
            f'{_pin_text(end, pin)} tolerates {limits["abs_max"]:g} V and {net} carries up to {volts:g} V: {remedy}'
        ),
    )


@contract('levels', family='logic', params=dict(net=NET, v_max=VALUE, ports=optional(many(PIN))))
def levels(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Between the ports on a net: every driver's high level (voh, minimum) is at least every receiver's vih and
    its low level (vol, maximum) at most the receiver's vil; an open-drain driver is held to the low level only.
    Every port there tolerates v_max, the highest voltage a driver's supply puts on the net (abs_max). ports=:
    these ports only, each of which has to be on the net; default: all, and a part on the net without a device
    model leaves the row unverified. Drivers are push_pull, tristate and open_drain ports, receivers input and
    tristate ports."""
    found, gaps = ([], []) if p.ports else _ports(graph, p.net)
    for pin in p.ports or ():
        ref, _, role = pin.rpartition('.')
        device = graph.device(ref)[1]
        limits = (device.props.get('ports') or {}).get(role) if device else None
        if limits is None:
            gaps.append(
                missing(
                    dict(what='ports', net=p.net, refs=[ref]),
                    (
                        graph.device(ref)[0],
                        f"{pin} is not a port of a device model: declare board.device('{ref}', ic(...)) with its limits",
                    ),
                )
            )
        else:
            found.append((graph.on_net(ref, role, p.net), pin, limits))
    checks = [*(end for end, _, _ in found), *gaps]
    for end, driver, d in found:
        for other, receiver, r in found:
            if driver == receiver or d['character'] not in _DRIVES or r['character'] not in _RECEIVES:
                continue
            sides = [('vol', d, driver), ('vil', r, receiver)] + (
                [] if d['character'] == 'open_drain' else [('voh', d, driver), ('vih', r, receiver)]
            )
            check, absent = (
                dict(what='levels', ref=driver.rpartition('.')[0], driver=driver, receiver=receiver),
                [port_limit(graph, pin, name)[1] for name, limits, pin in sides if limits.get(name) is None],
            )
            if absent:
                checks.append(missing(check, *absent))
                continue
            v = {name: _volts(limits[name]) for name, limits, _ in sides}
            high, low = 'voh' not in v or v['voh'] >= v['vih'], v['vol'] <= v['vil']
            said = (
                []
                if high
                else [
                    f'{_pin_text(end, driver)} drives high to {v["voh"]:g} V at least and {_pin_text(other, receiver)} needs {v["vih"]:g} V'
                ]
            )
            said += (
                []
                if low
                else [
                    f'{_pin_text(end, driver)} drives low to {v["vol"]:g} V at most and {_pin_text(other, receiver)} needs {v["vil"]:g} V or less'
                ]
            )
            checks.append(
                judge(
                    graph,
                    dict(check, **v),
                    high and low,
                    {
                        pin.rpartition('.')[0]: [name for name, limits, _ in sides if limits is own]
                        for pin, own in ((driver, d), (receiver, r))
                    },
                    '; '.join(said) + ': shift the level or fit a receiver with matching thresholds',
                )
            )
    return checks + [
        _tolerates(graph, end, pin, limits, p.net, p.v_max, 'shift the level or fit a part that tolerates it')
        for end, pin, limits in found
    ]


@contract(
    'i2c_bus',
    family='logic',
    subject=('sda', 'scl'),
    params=dict(
        sda=NET, scl=NET, rail=SUPPLY, volts=VALUE, min_ohm=optional(VALUE, 1e3), max_ohm=optional(VALUE, 10e3)
    ),
)
def i2c_bus(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Each of the two lines is pulled up to `rail` through min_ohm..max_ohm in sum and to no other supply rail;
    no port on them is a push-pull output; and every port on them tolerates `volts`, the highest voltage of
    that rail (abs_max). A part on the bus without a device model leaves the row unverified."""
    checks = []
    for line in (p.sda, p.scl):
        others = {
            rail: graph.resistance(line, rail).get('parts')
            for rail, kind in sorted(graph.rails.items())
            if kind == 'supply' and rail != p.rail
        }
        said = '; '.join(
            f'{line} is also pulled to {rail} through {", ".join(parts)}' for rail, parts in others.items() if parts
        )
        found, gaps = _ports(graph, line)
        checks += [
            graph.resistance(line, p.rail, min_ohm=p.min_ohm, max_ohm=p.max_ohm),
            dict(
                what='one_rail',
                a=line,
                b=p.rail,
                parts=sorted({part for parts in others.values() for part in parts or ()}),
                status='fail' if said else 'pass',
                **(dict(reason=f'{said}: a line has its pull-up to one rail, {p.rail}') if said else {}),
            ),
            *gaps,
        ]
        for end, pin, limits in found:
            pushes = limits['character'] == 'push_pull'
            checks += [
                end,
                dict(
                    what='open_drain',
                    ref=pin.rpartition('.')[0],
                    port=pin,
                    status='fail' if pushes else 'pass',
                    **(
                        dict(
                            reason=f'{_pin_text(end, pin)} is a push-pull output on {line}: an I2C line is driven open-drain'
                        )
                        if pushes
                        else {}
                    ),
                ),
                _tolerates(
                    graph,
                    end,
                    pin,
                    limits,
                    line,
                    p.volts,
                    f'pull the bus up to a rail every part on it tolerates, not {p.rail}, or shift the level',
                ),
            ]
    return checks


@contract(
    'level_shifter', family='switching', params=dict(device=REF, low=NET, high=NET, low_rail=SUPPLY, high_rail=SUPPLY)
)
def level_shifter(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """One n-channel FET between two open-drain lines: gate on the low rail, source on the low-side line, drain
    on the high-side line, a resistor pull-up from each line to its own rail, and the body diode from the low
    to the high side: off, current gets from low to high through the FET alone and not back."""
    dev, kind = p.device, is_kind(graph, p.device, 'nmos')
    if kind['status'] != 'pass':
        return [kind]
    off = {dev: 'off'}
    return [
        kind,
        graph.on_net(dev, 'g', p.low_rail),
        graph.on_net(dev, 's', p.low),
        graph.on_net(dev, 'd', p.high),
        graph.resistance(p.low, p.low_rail),
        graph.resistance(p.high, p.high_rail),
        graph.conducts(p.low, p.high, states=off, only=dev),
        graph.blocks(p.high, p.low, states=off, through=dev),
    ]


@contract(
    'termination',
    family='passive',
    subject='through',
    params=dict(driver=PIN, receiver=PIN, through=many(REF), min_ohm=VALUE, max_ohm=VALUE),
)
def termination(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """series_element from the driver pin to the receiver pin through the named resistors, with their resistance
    within min_ohm..max_ohm, and on the driver side: nothing but the driver and the first of them is on the
    driver's net."""
    series = CONTRACTS['series_element'].check(
        graph,
        SimpleNamespace(a=p.driver, b=p.receiver, through=p.through, min_ohm=p.min_ohm, max_ohm=p.max_ohm, avoid=()),
    )
    end = series[0]
    if 'node' not in end:
        return series
    between = [(ref, pad) for ref, pad in graph.pads_on(end['node']) if ref not in (end['ref'], p.through[0])]
    return [
        *series,
        dict(
            what='driver_side',
            a=end['node'],
            refs=sorted({ref for ref, _ in between}),
            status='fail' if between else 'pass',
            **(
                dict(
                    reason=f'{", ".join(f"{ref} pad {pad}" for ref, pad in between)} on {end["node"]} is between {p.driver} and {p.through[0]}: '
                    f'the series resistor belongs at the driver, before every load'
                )
                if between
                else {}
            ),
        ),
    ]


# ---- Part 8: switching ----
# One transistor between a higher node and a lower one, and the back-to-back pair.

_ROLES = dict(
    nmos=('g', 's', 'd'), pmos=('g', 's', 'd'), npn=('b', 'e', 'c'), pnp=('b', 'e', 'c')
)  # control, reference, far
_KINDS = dict(
    high=('nmos', 'npn'), low=('pmos', 'pnp')
)  # active_when -> on with the control above, or below, the reference
_LOW_SIDE = dict(device=REF, control=NET, return_net=RETURN, active_when=optional(one_of('high', 'low'), 'high'))


def _switch(graph, dev, active_when, control, high, low):
    """One transistor that joins `high` to `low` while `control` is at its active level and parts them otherwise.
    The reference role (source, emitter) of an n-type part is on `low`, that of a p-type part on `high`; the
    body diode is in every path search, so exchanged terminals also fail the off state."""
    kind = is_kind(graph, dev, *_KINDS[active_when])
    if kind['status'] != 'pass':
        return [kind]
    gate, reference, far = _ROLES[kind['found']]
    nets = {reference: low, far: high} if active_when == 'high' else {reference: high, far: low}
    return [
        kind,
        graph.on_net(dev, gate, control),
        graph.on_net(dev, far, nets[far]),
        graph.on_net(dev, reference, nets[reference]),
        graph.conducts(high, low, states={dev: 'on'}, only=dev),
        graph.blocks(high, low, states={dev: 'off'}, through=dev),
    ]


@contract('open_drain_pulldown', family='switching', params=dict(_LOW_SIDE, output=NET))
def open_drain_pulldown(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The device pulls `output` to `return_net` while `control` is at its active level and releases it otherwise."""
    return _switch(graph, p.device, p.active_when, p.control, p.output, p.return_net)


@contract('low_side_switch', family='switching', params=dict(_LOW_SIDE, load=NET))
def low_side_switch(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The device joins the low end of a load (`load`) to `return_net` while `control` is at its active level."""
    return _switch(graph, p.device, p.active_when, p.control, p.load, p.return_net)


@contract(
    'high_side_switch',
    family='switching',
    params=dict(device=REF, control=NET, supply=SUPPLY, output=NET, active_when=optional(one_of('low', 'high'), 'low')),
)
def high_side_switch(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The device joins `supply` to `output` while `control` is at its active level: a p-type part for 'low'; for
    'high' an n-type part, whose gate drive above the supply is not checked here. Where the off device still
    conducts back from output to supply (body diode), the row carries that as a note."""
    checks = _switch(graph, p.device, p.active_when, p.control, p.supply, p.output)
    back = graph.blocks(p.output, p.supply, states={p.device: 'off'}, through=p.device)
    if len(checks) > 1 and back['status'] == 'fail':
        checks.append(dict(what='note', status='pass', note=leak(back) + '.', path=back['path']))
    return checks


@contract(
    'bidirectional_isolation',
    family='switching',
    params=dict(
        devices=many(REF),
        a=NET,
        b=NET,
        control=NET,
        common=optional(one_of('source', 'drain'), 'source'),
        avoid=optional(many(REF), ()),
    ),
)
def bidirectional_isolation(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Two FETs of one channel type back to back between a (first device) and b (second): their `common` roles
    share a node that is neither a nor b, both gates are on `control`, the outer roles on a and b; both on, a
    conducts to b through them alone; both off, nothing conducts either way on the whole graph, except through
    the parts of a declared bypass (avoid=)."""
    if len(p.devices) != 2:
        return [
            dict(
                what='kind',
                expected=['nmos', 'pmos'],
                status='fail',
                reason='the contract takes two devices, the one on a and the one on b',
            )
        ]
    first, second = p.devices
    kinds = [is_kind(graph, first, 'nmos', 'pmos')]
    kinds.append(is_kind(graph, second, *([kinds[0]['found']] if kinds[0]['status'] == 'pass' else ('nmos', 'pmos'))))
    if any(kind['status'] != 'pass' for kind in kinds):
        return kinds
    inner, outer = ('s', 'd') if p.common == 'source' else ('d', 's')
    on, off = ({dev: state for dev in p.devices} for state in ('on', 'off'))
    return [
        *kinds,
        *graph.meet([f'{dev}.{inner}' for dev in p.devices], apart=(p.a, p.b)),
        *(graph.on_net(dev, 'g', p.control) for dev in p.devices),
        graph.on_net(first, outer, p.a),
        graph.on_net(second, outer, p.b),
        graph.conducts(p.a, p.b, states=on, only=p.devices),
        graph.blocks(p.a, p.b, states=off, avoid=p.avoid),
        graph.blocks(p.b, p.a, states=off, avoid=p.avoid),
    ]


# ---- Part 9: protection ----
# Reverse polarity, diode orientation and clamps.


@contract(
    'reverse_polarity',
    family='protection',
    params=dict(
        device=REF,
        input=NET,
        output=NET,
        return_net=RETURN,
        avoid=optional(many(REF), ()),
        backfed=optional(VALUE, False),
        guard=optional(REF),
    ),
)
def reverse_polarity(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A series p-channel FET in the supply line (drain on input, source on output, gate to return_net through
    resistors only) or a series diode (anode on input): current gets from input to output through the device
    alone, forward through its diode, and nothing gets back from output to input through it. avoid=: the
    parts of a declared second path.
    backfed=True: something else can hold output up (a charger on a battery line). A FET whose gate only goes to
    return_net then turns on from the output side while the input is reversed and feeds the reversed source; a
    guard has to lift the gate to output: guard= names the p-channel FET whose channel joins output (source) to
    the gate (drain). Whether its drive turns it on with the input reversed, and off with it the right way round,
    is a matter of levels: check it in modes (expect.off / expect.on of both devices)."""
    dev, kind = p.device, is_kind(graph, p.device, 'pmos', 'diode')
    if kind['status'] != 'pass':
        return [kind]
    fet, off = kind['found'] == 'pmos', {p.device: 'off'}
    entry, exit_ = ('d', 's') if fet else ('a', 'k')
    checks = [
        kind,
        graph.on_net(dev, entry, p.input),
        graph.on_net(dev, exit_, p.output),
        graph.cut(p.input, p.output, (dev, *p.avoid), states=off),
        graph.blocks(p.output, p.input, states=off, through=dev),
    ]
    gate = graph.terminal(dev, 'g') if fet else None
    if gate:
        checks += (
            [gate, graph.conducts(gate['node'], p.return_net, only=('resistor', 'link'))] if 'node' in gate else [gate]
        )
    if p.guard or p.backfed:
        checks += _gate_guard(graph, p, gate)
    return checks


def _gate_guard(graph: Graph, p: SimpleNamespace, gate: Check | None) -> list[Check]:
    """reverse_polarity's guard: a p-channel FET from output (source) to the protection FET's gate (drain)."""
    check = dict(what='guard', ref=p.device, guard=p.guard)
    if gate is None:
        return [dict(check, status='fail', reason=f'{p.device} is a diode: guard= applies to a p-channel FET')]
    if not p.guard:
        return [
            dict(
                check,
                status='fail',
                reason=f'{p.output} is held up from elsewhere (backfed): with {p.input} reversed, {p.device} sees its '
                f'source at {p.output} and its gate at {p.return_net}, turns on and feeds the reversed source. Fit a '
                f'p-channel FET with its source on {p.output} and its drain on the gate of {p.device}, turned on while '
                f'{p.input} is reversed, and name it as guard=',
            )
        ]
    kind = is_kind(graph, p.guard, 'pmos')
    if kind['status'] != 'pass' or 'node' not in gate:
        return [kind]
    return [
        kind,
        graph.on_net(p.guard, 's', p.output),
        graph.on_net(p.guard, 'd', gate['net'], label=f'the gate of {p.device}'),
    ]


@contract('diode_orientation', family='protection', params=dict(device=REF, anode=NET, cathode=NET))
def diode_orientation(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The diode's anode is on `anode` and its cathode on `cathode` (freewheel, LED, OR-ing and matrix diodes)."""
    kind = is_kind(graph, p.device, 'diode')
    return (
        [kind]
        if kind['status'] != 'pass'
        else [kind, graph.on_net(p.device, 'a', p.anode), graph.on_net(p.device, 'k', p.cathode)]
    )


def _clamp_roles(device, prefix=''):
    """(I/O roles, ground groups, supply roles) of a clamp device. One role of each ground group has to be on
    the return net. An ic: by port character. A diode: the cathode is the I/O and the anode the ground; a
    bidirectional one has either pad on either. An array: its members together."""
    if device.kind == 'ic':
        by = {name: port['character'] for name, port in device.props['ports'].items()}
        return (
            [prefix + n for n, c in by.items() if c not in ('ground', 'supply', 'nc')],
            [[prefix + n] for n, c in by.items() if c == 'ground'],
            [prefix + n for n, c in by.items() if c == 'supply'],
        )
    if device.kind == 'diode':
        both = [prefix + 'a', prefix + 'k']
        return (both, [both], []) if device.props.get('bidirectional') else (both[1:], [both[:1]], [])
    found = [_clamp_roles(member, f'{prefix}{name}.') for name, member in device.members().items() if name]
    return tuple([role for part in found for role in part[i]] for i in range(3))


@contract('clamp', family='protection', params=dict(device=REF, lines=many(NET), return_net=RETURN, rail=optional(NET)))
def clamp(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Every line is on an I/O role of the device, its ground roles are on `return_net` and its supply roles on
    `rail` (None: left unconnected)."""
    kind = is_kind(graph, p.device, 'ic', 'diode', 'array')
    if kind['status'] != 'pass':
        return [kind]
    io, grounds, supply = _clamp_roles(graph.device(p.device)[1])
    return [
        kind,
        *(graph.among(p.device, io, line) for line in p.lines),
        *(graph.among(p.device, group, p.return_net) for group in grounds),
        *(graph.on_net(p.device, role, p.rail) for role in supply),
    ]


# ---- Part 10: timing ----
# An RC time constant and the load a crystal sees. Both report through bounded (Part 3), as the edge expectations
# of modes (settles, rise, fall) do.


@contract(
    'rc_time',
    family='passive',
    params=dict(node=NET, charge=NET, return_net=RETURN, min_s=optional(VALUE), max_s=optional(VALUE)),
)
def rc_time(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """The resistance from `node` to `charge` times the capacitance from `node` to `return_net` is within
    min_s..max_s seconds, at nominal values (reset delay, debounce, filter corner)."""
    r, c = graph.resistance(p.node, p.charge), graph.capacitance(p.node, p.return_net)
    if 'ohms' not in r or 'farads' not in c:
        return [r, c]
    tau = r['ohms'] * c['farads']
    return [
        r,
        c,
        bounded(
            dict(what='time', node=p.node),
            tau,
            min_s=p.min_s,
            max_s=p.max_s,
            remedy='change the resistor or the capacitor',
            said=f'{p.node} settles in {si(tau, "s")} ({", ".join(r["parts"])} {r["ohms"]:g} ohm times {", ".join(c["parts"])} {si(c["farads"], "F")})',
        ),
    ]


@contract(
    'crystal_load',
    family='passive',
    params=dict(device=REF, return_net=RETURN, stray=VALUE, tolerance=optional(VALUE, 0.1)),
)
def crystal_load(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Each crystal pad has a capacitor to `return_net`, and the two in series plus `stray` (farads per the layout
    and the oscillator pins, stated in the declaration) are the crystal's load capacitance c_load within the
    relative tolerance."""
    dev, kind = p.device, is_kind(graph, p.device, 'crystal')
    if kind['status'] != 'pass':
        return [kind]
    ends = [graph.terminal(dev, role) for role in ('a', 'b')]  # two pads that may be exchanged: no pad claim to rest on
    caps = [graph.capacitance(end['node'], p.return_net) for end in ends]
    checks, check = [kind, *caps], dict(what='load', ref=dev, stray=p.stray, tolerance=p.tolerance)
    if not all('farads' in c for c in caps):
        return checks
    wanted = graph.device(dev)[1].props.get('c_load')
    if wanted is None:
        return [
            *checks,
            missing(
                check,
                (
                    graph.device(dev)[0],
                    f'{dev}: the load capacitance is not stated: give c_load= in its device model (crystal(..., c_load=...))',
                ),
            ),
        ]
    (ca, cb), (pa, pb) = (c['farads'] for c in caps), (', '.join(c['parts']) for c in caps)
    load = ca * cb / (ca + cb) + p.stray
    return [
        *checks,
        judge(
            graph,
            dict(check, farads=float(f'{load:.6g}'), expected=wanted),
            abs(load - wanted) <= p.tolerance * wanted,
            {dev: ('c_load',)},
            reason=(
                f'{dev} is loaded with {si(load, "F")} ({pa} {si(ca, "F")} on pad {ends[0]["pads"][0]} in series with {pb} {si(cb, "F")} on pad {ends[1]["pads"][0]}, '
                f'plus {si(p.stray, "F")} stray) and is specified at {si(wanted, "F")}: fit {si(2 * (wanted - p.stray), "F")} on each pad'
            ),
        ),
    ]


# ---- Part 11: access ----
# What a bench or a fixture can reach.


@contract('test_access', family='access', params=dict(net=NET))
def test_access(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A contact of a fitted connector (a test point is a connector of one contact) is on the net, or on a net
    joined with it through declared series parts. Without one, a part there that has no device model leaves the
    row unverified: it may be the test pad."""
    nets = graph.logical(p.net)
    for net in nets:
        for ref, contact, limits in graph.ports_on(net):
            if limits['character'] == 'contact':
                return [graph.on_net(ref, contact, net) | dict(what='access', ref=ref, contact=contact, net=net)]
    check = dict(what='access', net=p.net)
    blind = sorted({ref for net in nets for ref, _ in graph.pads_on(net) if ref not in graph.devices})
    if blind:
        return [
            missing(
                dict(check, refs=blind),
                *(
                    (
                        ref,
                        f"{ref} has a pad on {p.net} and no device model: declare board.device('{ref}', connector(...)) "
                        'if it is a test pad or a connector, else its own model',
                    )
                    for ref in blind
                ),
            )
        ]
    return [
        dict(
            check,
            status='fail',
            reason=f'{p.net} has no test pad or connector contact: add a test point and declare it with '
            'board.device(ref, connector((1,)))',
        )
    ]


# ---- Part 12: supply integrity ----
# Interchangeable pin pools, pin connections in named population variants, and the operating envelope of a fixed
# linear supply. No typical value becomes a bound.


@contract(
    'pin_pool', family='basic', params=dict(pins=many(PIN), nets=many(NET), allow_unconnected=optional(VALUE, True))
)
def pin_pool(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """Each expected net occurs exactly once in the declared interchangeable pin pool.

    The pool is authored from device capabilities, not inferred from wiring.
    Unbound spare pads are allowed only when allow_unconnected=True.
    """
    if not p.pins or len(set(p.pins)) != len(p.pins) or len(set(p.nets)) != len(p.nets):
        return [dict(what='pin-pool', status='fail', reason='Pin pool needs unique pins and unique expected nets')]
    terminals = [graph.pin(pin) for pin in p.pins]
    actual = Counter(t.get('net') for t in terminals if 'net' in t)
    expected = Counter(p.nets)
    if p.allow_unconnected:
        actual.pop(None, None)
    return [
        *terminals,
        dict(
            what='pin-pool',
            pins=p.pins,
            actual={str(k): v for k, v in actual.items()},
            expected=dict(expected),
            status='pass' if actual == expected else 'fail',
            reason='Pin pool does not carry each declared net exactly once; '
            'check capability, duplicated signals and lost connections',
        ),
    ]


@contract('population_pin_on', family='basic', params=dict(pin=PIN, net=optional(NET), variants=many(VALUE)))
def population_pin_on(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A required pin connection in named population variants; other variants skip.

    A missing/DNP part in a requested variant fails rather than silently skipping.
    """
    ref, _, role = p.pin.rpartition('.')
    netlist = graph.netlists[ref.rpartition('/')[0]]
    variant = netlist.variant
    if not p.variants or any(v not in netlist.variants for v in p.variants):
        return [
            dict(
                what='population-pin',
                ref=ref,
                status='fail',
                reason='Name existing population variants; '
                'an empty or misspelled scope cannot silently skip every check',
            )
        ]
    if variant not in p.variants:
        return [dict(what='population-pin', ref=ref, status='pass', skipped=f'not asked of variant {variant}')]
    return [graph.on_net(ref, role, p.net)]


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


@contract(
    'linear_supply_range',
    family='power',
    params=dict(
        device=REF,
        input=NET,
        output=NET,
        return_net=RETURN,
        input_min_v=VALUE,
        input_max_v=VALUE,
        required_min_v=VALUE,
        required_max_v=VALUE,
        load_a=optional(VALUE),
        distribution_drop_v=optional(VALUE, 0.0),
    ),
)
def linear_supply_range(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """LDO pin roles, regulation headroom, delivered voltage, current and heat.

    Input bounds are at VIN under load; distribution_drop_v is a separate
    non-negative worst-case output-path loss. Check each operating scenario.
    Missing load/dropout/thermal limits are unverified, not zero. This is a DC
    envelope, not transient stability, thermal simulation or reverse isolation.
    """
    kind = is_kind(graph, p.device, 'linear_supply')
    if kind['status'] != 'pass':
        return [kind]
    numbers = (p.input_min_v, p.input_max_v, p.required_min_v, p.required_max_v, p.distribution_drop_v)
    valid = all(_finite(v) for v in numbers)
    valid = (
        valid
        and 0 <= p.input_min_v <= p.input_max_v
        and 0 <= p.required_min_v <= p.required_max_v
        and p.distribution_drop_v >= 0
    )
    valid = valid and (p.load_a is None or (_finite(p.load_a) and p.load_a >= 0))
    if not valid:
        return [
            dict(
                what='supply-range',
                ref=p.device,
                status='fail',
                reason='Supply envelope requires finite, ordered non-negative bounds',
            )
        ]
    props = graph.device(p.device)[1].props
    checks = [
        kind,
        graph.on_net(p.device, 'vin', p.input),
        graph.on_net(p.device, 'out', p.output),
        graph.on_net(p.device, 'gnd', p.return_net),
    ]
    lo = props['output_v'] * (1 - props['tolerance'])
    hi = props['output_v'] * (1 + props['tolerance'])
    base = dict(ref=p.device, input_min_v=p.input_min_v, input_max_v=p.input_max_v)
    uses = {p.device: ('output_v', 'tolerance')}
    checks.append(_input_rating(graph, p, props, base))
    checks.append(
        judge(
            graph,
            dict(base, what='ideal-headroom', minimum_output_v=lo),
            p.input_min_v >= lo,
            uses,
            reason=f'{p.device}: VIN minimum {p.input_min_v:g} V is below even the lowest regulated output {lo:g} V; '
            'a linear regulator cannot maintain regulation',
        )
    )
    delivered = lo - p.distribution_drop_v
    checks.append(
        judge(
            graph,
            dict(base, what='output-window', output_low_v=delivered, output_high_v=hi),
            delivered >= p.required_min_v and hi <= p.required_max_v,
            uses,
            reason=f'{p.device}: delivered regulated range {delivered:g}..{hi:g} V does not fit required '
            f'{p.required_min_v:g}..{p.required_max_v:g} V',
        )
    )
    checks.append(_dropout(graph, p, props, base, hi))
    checks.extend(_load_limits(graph, p, props, base, lo))
    en = props['ports'].get('en') or {}
    if en.get('vih') is not None or en.get('vil') is not None:  # thresholds stated: the static enable check
        checks.extend(_enable_static(graph, p.device, props, p, required=False))
    return checks


def _input_rating(graph, p, props, base):
    """The largest VIN against the part's operating input limit."""
    check = dict(base, what='input-rating')
    if props.get('input_max_v') is None:
        return missing(check, (p.device, f'{p.device}: state operating input_max_v'))
    return judge(
        graph,
        dict(check, limit=props['input_max_v']),
        p.input_max_v <= props['input_max_v'],
        {p.device: ('input_max_v',)},
        reason=f'{p.device}: VIN maximum {p.input_max_v:g} V exceeds operating input limit {props["input_max_v"]:g} V',
    )


def _dropout(graph, p, props, base, hi):
    """The smallest VIN against the highest output plus the guaranteed dropout."""
    dropout = props.get('dropout_max_v')
    q = dict(base, what='dropout', highest_output_v=hi)
    if dropout is None:
        return missing(
            q,
            (
                p.device,
                f'{p.device}: supply a guaranteed dropout_max_v at the declared load and temperature; '
                'typical dropout is not a bound',
            ),
        )
    return judge(
        graph,
        dict(q, dropout_max_v=dropout, margin_v=p.input_min_v - hi - dropout),
        p.input_min_v >= hi + dropout,
        {p.device: ('output_v', 'tolerance', 'dropout_max_v')},
        reason=f'{p.device}: VIN minimum {p.input_min_v:g} V is below output maximum plus dropout ({hi + dropout:g} V)',
    )


def _load_limits(graph, p, props, base, lo):
    """The load current and the operating dissipation against the part's bounds."""
    checks = []
    for name, prop in (('current', 'current_max_a'), ('dissipation', 'dissipation_max_w')):
        q = dict(base, what=name, load_a=p.load_a)
        if (
            p.load_a is None
            or props.get(prop) is None
            or (name == 'dissipation' and props.get('quiescent_max_a') is None)
        ):
            needed = ' and quiescent_max_a' if name == 'dissipation' else ''
            checks.append(
                missing(q, (p.device, f'{p.device}: state load_a, an operating {prop} bound{needed} for this scenario'))
            )
            continue
        if name == 'current':
            value = p.load_a
        else:
            value = max(0.0, p.input_max_v - lo) * p.load_a + p.input_max_v * props['quiescent_max_a']
        uses = (prop, 'output_v', 'tolerance', *(() if name == 'current' else ('quiescent_max_a',)))
        checks.append(
            judge(
                graph,
                dict(q, calculated=value, limit=props[prop]),
                value <= props[prop],
                {p.device: uses},
                reason=f'{p.device}: {name} {value:g} exceeds operating bound {props[prop]:g}',
            )
        )
    return checks


def _enable_static(graph, dev, props, p, required):
    """The enable pad where its level follows from the wiring alone: on the input net (high whenever the input
    is), on the return (always off). Elsewhere its level belongs to a mode: m.expect.enabled checks it there.
    required: whether a missing threshold leaves the row unverified (the switching supply) or the check is
    left out (a linear supply whose model states no thresholds)."""
    end = graph.terminal(dev, 'en')
    if 'node' not in end or end['status'] == 'fail':
        return [end]
    limits = props['ports']['en']
    check = dict(what='enable', ref=dev, net=end['net'])
    if end['net'] == p.return_net:
        return [
            dict(
                check,
                status='fail',
                reason=f'{dev} en ({pads_text(end["pads"])}) is tied to {p.return_net}: it never turns on',
            )
        ]
    if end['net'] != p.input:
        return [
            dict(
                check,
                status='pass',
                skipped=f'{dev} en is on {end["net"] or "no net"}: its level is set in a mode; '
                f"check it there with m.expect.enabled('{dev}')",
            )
        ]
    if limits.get('vih') is None:
        if not required:
            return []
        return [
            missing(check, (dev, f'{dev}: en is tied to {p.input}: state enable_on_v= (its guaranteed on threshold)'))
        ]
    return [
        judge(
            graph,
            dict(check, enable_on_v=limits['vih'], input_min_v=p.input_min_v),
            p.input_min_v >= limits['vih'],
            {dev: ('enable_on_v',)},
            reason=f'{dev}: en is tied to {p.input}, whose minimum {p.input_min_v:g} V is below its on threshold '
            f'{limits["vih"]:g} V',
        )
    ]


def _envelope(p):
    """None when the stated envelope is finite, ordered and non-negative, else the failing check."""
    numbers = (p.input_min_v, p.input_max_v, p.required_min_v, p.required_max_v)
    valid = all(_finite(v) for v in numbers) and 0 <= p.input_min_v <= p.input_max_v
    valid = valid and 0 <= p.required_min_v <= p.required_max_v
    valid = valid and (p.load_a is None or (_finite(p.load_a) and p.load_a >= 0))
    if valid:
        return None
    return dict(
        what='supply-range',
        ref=p.device,
        status='fail',
        reason='Supply envelope requires finite, ordered non-negative bounds',
    )


STATIC_ONLY = 'static bounds only: loop stability, ripple, transient response and thermal behaviour are not inferred'


@contract(
    'switching_supply_range',
    family='power',
    params=dict(
        device=REF,
        input=NET,
        output=NET,
        return_net=RETURN,
        input_min_v=VALUE,
        input_max_v=VALUE,
        required_min_v=VALUE,
        required_max_v=VALUE,
        load_a=optional(VALUE),
    ),
)
def switching_supply_range(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A switching regulator against an independently stated envelope: its pins on the input, output and return;
    the input range at VIN against its operating range and under-voltage lockout; the output it regulates (from
    the feedback divider on the netlist, with the reference and resistor tolerances, or its fixed output) against
    the required window and its adjustable range; what its topology can do at all (a buck no higher than its input
    minus headroom_v, a boost no lower than its input); the ideal duty against duty_max and the minimum on- and
    off-times where stated; the load against its output current; an enable pad tied to the input or the return.
    Missing bounds are unverified, never zero; a failure outranks missing evidence. Static bounds only."""
    kind = is_kind(graph, p.device, 'switching_supply')
    if kind['status'] != 'pass':
        return [kind]
    bad = _envelope(p)
    if bad:
        return [bad]
    dev, props = p.device, graph.device(p.device)[1].props
    roles = props['ports']
    checks = [kind, graph.on_net(dev, 'vin', p.input), graph.on_net(dev, 'gnd', p.return_net)]
    if 'out' in roles:
        checks.append(graph.on_net(dev, 'out', p.output))
    base = dict(ref=dev, input_min_v=p.input_min_v, input_max_v=p.input_max_v)
    checks += _switching_input(graph, p, props, base)
    output, more = _switching_output(graph, p, props, base)
    checks += more
    if output is not None:
        checks += _switching_topology(graph, p, props, base, *output)
        checks += _switching_timing(graph, p, props, base, *output)
    checks.append(_switching_current(graph, p, props, base))
    if 'en' in roles:
        checks += _enable_static(graph, dev, props, p, required=True)
    checks.append(dict(what='scope', ref=dev, status='pass', note=f'{dev}: {STATIC_ONLY}.'))
    return checks


def _switching_input(graph, p, props, base):
    """The input range against the operating range and the under-voltage lockout."""
    dev, checks = p.device, []
    for name, ok, words in (
        (
            'input_min_v',
            lambda v: p.input_min_v >= v,
            f'VIN minimum {p.input_min_v:g} V is below its operating minimum',
        ),
        ('input_max_v', lambda v: p.input_max_v <= v, f'VIN maximum {p.input_max_v:g} V exceeds its operating maximum'),
        (
            'uvlo_max_v',
            lambda v: p.input_min_v >= v,
            f'VIN minimum {p.input_min_v:g} V is below its highest UVLO threshold',
        ),
    ):
        check = dict(base, what=name.removesuffix('_v').replace('_', '-'))
        if props.get(name) is None:
            checks.append(missing(check, (dev, f'{dev}: state {name}= from its datasheet (a guaranteed bound)')))
            continue
        checks.append(
            judge(
                graph,
                dict(check, limit=props[name]),
                ok(props[name]),
                {dev: (name,)},
                f'{dev}: {words} {props[name]:g} V',
            )
        )
    return checks


def _tolerance(graph, parts):
    """The relative tolerance of a network of resistors: the largest of theirs (a network of resistors each
    within its tolerance is within the largest); None and the gaps where one does not state it."""
    gaps, tols = [], []
    for ref in parts:
        tol = (graph.device(ref)[1].props if graph.device(ref)[1] else {}).get('tol')
        if tol is None:
            gaps.append(
                (
                    graph.device(ref)[0],
                    f'{ref}: its tolerance is not stated: give resistor(tol=...) in its device model',
                )
            )
        else:
            tols.append(tol)
    return (None, gaps) if gaps else (max(tols, default=0.0), [])


def _switching_output(graph, p, props, base):
    """((lowest, highest) regulated output, checks): from the fixed output, or from the feedback divider."""
    dev = p.device
    if props.get('output_v') is not None:
        lo, hi = props['output_v'] * (1 - props['tolerance']), props['output_v'] * (1 + props['tolerance'])
        uses = ('output_v', 'tolerance')
        check = dict(base, what='output', fixed=True)
        divider = []
    else:
        tap = graph.terminal(dev, 'fb')
        if 'node' not in tap or tap['status'] == 'fail':
            return None, [tap]
        upper, lower = graph.resistance(p.output, tap['node']), graph.resistance(tap['node'], p.return_net)
        divider = [tap, upper, lower]
        if upper.get('ohms') is None or not lower.get('ohms'):
            return None, divider
        tol, gaps = _tolerance(graph, [*upper['parts'], *lower['parts']])
        if gaps:
            return None, [*divider, missing(dict(base, what='output', divider=True), *gaps)]
        vref, vt = props['vref_v'], props['vref_tol']
        lo = vref * (1 - vt) * (1 + upper['ohms'] * (1 - tol) / (lower['ohms'] * (1 + tol)))
        hi = vref * (1 + vt) * (1 + upper['ohms'] * (1 + tol) / (lower['ohms'] * (1 - tol)))
        uses = ('vref_v', 'vref_tol')
        check = dict(base, what='output', upper_ohm=upper['ohms'], lower_ohm=lower['ohms'], resistor_tol=tol)
    lo, hi = float(f'{lo:.6g}'), float(f'{hi:.6g}')
    checks = [
        *divider,
        judge(
            graph,
            dict(check, output_low_v=lo, output_high_v=hi, note=f'{dev} regulates {p.output} to {lo:g}..{hi:g} V.'),
            lo >= p.required_min_v and hi <= p.required_max_v,
            {dev: uses},
            reason=f'{dev}: regulated output {lo:g}..{hi:g} V does not fit required {p.required_min_v:g}..{p.required_max_v:g} V',
        ),
    ]
    for name, ok in (('output_min_v', lambda v: lo >= v), ('output_max_v', lambda v: hi <= v)):
        if props.get(name) is not None:
            checks.append(
                judge(
                    graph,
                    dict(base, what=name.replace('_', '-'), limit=props[name]),
                    ok(props[name]),
                    {dev: (name, *uses)},
                    reason=f'{dev}: regulated output {lo:g}..{hi:g} V lies outside its adjustable range '
                    f'({name} {props[name]:g} V)',
                )
            )
    return (lo, hi), checks


def _switching_topology(graph, p, props, base, lo, hi):
    """What the topology can deliver at all from the stated input range."""
    dev, topology = p.device, props['topology']
    check = dict(base, what='topology', topology=topology, output_low_v=lo, output_high_v=hi)
    if topology == 'buck':
        headroom = props.get('headroom_v')
        if hi > p.input_min_v:
            return [
                dict(
                    check,
                    status='fail',
                    reason=f'{dev}: a buck cannot deliver {hi:g} V from a VIN minimum of {p.input_min_v:g} V',
                )
            ]
        if headroom is None:
            return [
                missing(
                    check, (dev, f'{dev}: state headroom_v= (the least VIN above VOUT it regulates with, at the load)')
                )
            ]
        return [
            judge(
                graph,
                dict(check, headroom_v=headroom),
                p.input_min_v >= hi + headroom,
                {dev: ('headroom_v',)},
                reason=f'{dev}: VIN minimum {p.input_min_v:g} V is below output maximum plus headroom ({hi + headroom:g} V)',
            )
        ]
    if topology == 'boost':
        if p.input_max_v >= lo:
            return [
                dict(
                    check,
                    status='fail',
                    reason=f'{dev}: a boost cannot deliver {lo:g} V from a VIN of up to {p.input_max_v:g} V: '
                    'its output follows the input above the set point',
                )
            ]
        return [dict(check, status='pass')]
    return [dict(check, status='pass', note=f'{dev}: a buck-boost delivers above and below its input.')]


def _switching_timing(graph, p, props, base, lo, hi):
    """The ideal (lossless) duty cycle over the envelope against duty_max and the minimum on- and off-times, where
    the datasheet states them. Losses move the duty towards its limits; a buck-boost's duty depends on its mode
    and is not inferred."""
    dev, topology, checks = p.device, props['topology'], []
    stated = [n for n in ('duty_max', 'on_time_min_s', 'off_time_min_s') if props.get(n) is not None]
    if not stated:
        return []
    if topology == 'buck-boost':
        return [dict(base, what='duty', status='pass', skipped=f'{dev}: the duty of a buck-boost depends on its mode')]
    if topology == 'buck':
        d_min, d_max = lo / p.input_max_v if p.input_max_v else 0.0, hi / p.input_min_v if p.input_min_v else 1.0
    else:
        d_min, d_max = 1 - p.input_max_v / lo, 1 - p.input_min_v / hi
    d_min, d_max = float(f'{d_min:.4g}'), float(f'{d_max:.4g}')
    base = dict(base, what='duty', duty_min=d_min, duty_max=d_max)
    if props.get('duty_max') is not None:
        checks.append(
            judge(
                graph,
                dict(base, limit=props['duty_max']),
                d_max <= props['duty_max'],
                {dev: ('duty_max',)},
                reason=f'{dev}: the ideal duty reaches {d_max:.3g}, above its maximum duty {props["duty_max"]:g}',
            )
        )
    for name, duty, said in (('on_time_min_s', d_min, 'on'), ('off_time_min_s', 1 - d_max, 'off')):
        if props.get(name) is None:
            continue
        check = dict(base, what=f'{said}-time', limit_s=props[name])
        if props.get('frequency_hz') is None:
            checks.append(missing(check, (dev, f'{dev}: state frequency_hz=(min, max) to check its {name}')))
            continue
        seconds = duty / props['frequency_hz'][1]
        checks.append(
            judge(
                graph,
                dict(check, seconds=float(f'{seconds:.4g}')),
                seconds >= props[name],
                {dev: (name, 'frequency_hz')},
                reason=f'{dev}: the shortest {said}-time {si(seconds, "s")} at {si(props["frequency_hz"][1], "Hz")} is '
                f'below its minimum {si(props[name], "s")}',
            )
        )
    return checks


def _switching_current(graph, p, props, base):
    check = dict(base, what='current', load_a=p.load_a)
    if p.load_a is None or props.get('current_max_a') is None:
        return missing(check, (p.device, f'{p.device}: state load_a and an operating current_max_a for this scenario'))
    return judge(
        graph,
        dict(check, limit=props['current_max_a']),
        p.load_a <= props['current_max_a'],
        {p.device: ('current_max_a',)},
        reason=f'{p.device}: load {p.load_a:g} A exceeds its output current {props["current_max_a"]:g} A',
    )


# ---- Part 13: charging ----
# A charger against the limits of the pack it charges: the current its programming resistor sets, its regulation
# voltage, and whether it senses the pack's temperature where the pack requires it. From the netlist alone.


def _pack(p):
    """(the pack facts, a check of their evidence)."""
    pack = p.pack if isinstance(p.pack, Mapping) else {}
    check = dict(what='pack', status='pass')
    needed = ('charge_voltage_max_v', 'charge_current_max_a', 'evidence')
    if not all(pack.get(k) is not None for k in needed):
        return pack, dict(
            check, status='fail', reason='pack= is battery(charge_voltage_max_v=, charge_current_max_a=, evidence=)'
        )
    ev = pack['evidence']
    if not ev.get('reviewed') or 'electrical' not in ev.get('checked', ()):
        return pack, dict(
            check,
            status='unverified',
            reason=f'the pack limits of {ev.get("mpn")} are not reviewed against {ev.get("source")}: '
            "give its Evidence reviewed= and checked=('electrical',)",
        )
    return pack, dict(check, mpn=ev['mpn'], note=f'Pack {ev["mpn"]} limits from {ev["source"]}.')


@contract(
    'charge_limits',
    family='power',
    params=dict(
        device=REF,
        supply=NET,
        battery=NET,
        return_net=RETURN,
        pack=VALUE,
        sensor=optional(PIN),
        min_current_a=optional(VALUE),
        input_limit_a=optional(VALUE),
        input_max_v=optional(VALUE),
        battery_min_v=optional(VALUE),
    ),
)
def charge_limits(graph: Graph, p: SimpleNamespace) -> list[Check]:
    """A charger (charger(...)) against the pack it charges (pack=battery(...)): its pins on supply, battery and
    return; the charge current, from the resistor on its prog pad with the formula and resistor tolerances (a
    register-programmed part: its stated power-up default), at most the pack's charge_current_max_a (and at least
    min_current_a when given); its regulation voltage at its highest at most the pack's charge_voltage_max_v;
    where the pack states a temperature window, its ts pad on a sensor network (a thermistor on the board, or
    the pin `sensor` where the pack's own thermistor comes in), not tied off. With `input_limit_a`, `input_max_v`
    and `battery_min_v` (a current limit upstream of the charger, stated by the board and established by its own
    rows) the charge current is also bounded by power: at most input_max_v * input_limit_a / battery_min_v,
    conversion losses ignored; that bound stands in for a register default the datasheet does not give.
    Termination, precharge, timers and thermal regulation are not inferred."""
    kind = is_kind(graph, p.device, 'charger')
    if kind['status'] != 'pass':
        return [kind]
    dev, props = p.device, graph.device(p.device)[1].props
    pack, pack_check = _pack(p)
    checks = [
        kind,
        pack_check,
        graph.on_net(dev, 'vin', p.supply),
        graph.on_net(dev, 'bat', p.battery),
        graph.on_net(dev, 'gnd', p.return_net),
    ]
    if pack_check['status'] == 'fail':
        return checks
    checks += _charge_current(graph, p, props, pack)
    checks.append(_regulation(graph, p, props, pack))
    if pack.get('temperature_c'):
        checks += _temperature_sense(graph, p, props, pack)
    checks.append(
        dict(
            what='scope',
            ref=dev,
            status='pass',
            note=f'{dev}: termination, precharge, timers and thermal regulation are not inferred.',
        )
    )
    return checks


def _charge_current(graph, p, props, pack):
    """The programmed charge current against the pack's limit (and the least the board needs)."""
    dev, limit = p.device, pack['charge_current_max_a']
    base = dict(ref=dev, what='charge-current', limit_a=limit)
    bound = _input_bound(p)
    if isinstance(bound, dict):
        return [bound]
    if props['programmed'] == 'registers':
        default = props.get('default_current_a')
        if default is None and bound is not None:
            return _bounded_current(graph, p, base, bound, limit)
        if default is None:
            return [
                missing(
                    base,
                    (
                        dev,
                        f'{dev}: its charge current lives in registers: state its power-up default '
                        'default_current_a= from the datasheet (what it charges at before firmware sets it)',
                    ),
                )
            ]
        low = high = default
        uses, said = ('default_current_a',), f'charges at its power-up default {si(default, "A")}'
        checks = []
    else:
        if props.get('prog_k') is None or props.get('prog_tol') is None:
            return [missing(base, (dev, f'{dev}: state prog_k= and prog_tol= (the datasheet formula I = prog_k / R)'))]
        tap = graph.terminal(dev, 'prog')
        if 'node' not in tap or tap['status'] == 'fail':
            return [tap]
        found = graph.resistance(tap['node'], p.return_net)
        if found['status'] == 'fail':
            return [
                tap,
                dict(
                    found,
                    status='fail',
                    reason=f'{dev} prog ({pads_text(tap["pads"])}) has no resistor to {p.return_net}: '
                    f'the charge current is not set ({found["reason"]})',
                ),
            ]
        if found.get('ohms') is None:
            return [tap, found]
        if not found['ohms']:
            return [tap, dict(found, status='fail', reason=f'{dev} prog is shorted to {p.return_net}')]
        tol, gaps = _tolerance(graph, found['parts'])
        if gaps:
            return [tap, found, missing(base, *gaps)]
        k, kt, ohms = props['prog_k'], props['prog_tol'], found['ohms']
        low, high = k * (1 - kt) / (ohms * (1 + tol)), k * (1 + kt) / (ohms * (1 - tol))
        uses = ('prog_k', 'prog_tol')
        said = f'{", ".join(found["parts"])} ({si(ohms, "ohm")}, {tol:.0%}) programs {si(low, "A")}..{si(high, "A")}'
        checks = [tap, found]
        base = dict(base, prog_ohm=ohms, resistor_tol=tol)
    if bound is not None and bound[0] < high:
        high, said = bound[0], f'{said}; at most {si(bound[0], "A")} by the input limit ({bound[1]})'
    low, high = float(f'{low:.6g}'), float(f'{high:.6g}')
    base = dict(base, current_low_a=low, current_high_a=high)
    checks.append(
        judge(
            graph,
            dict(base, note=f'{dev}: {said}, within the pack limit {si(limit, "A")}.'),
            high <= limit,
            {dev: uses},
            reason=f'{dev}: {said}, above the pack limit {si(limit, "A")}',
        )
    )
    if p.min_current_a is not None:
        checks.append(
            judge(
                graph,
                dict(base, what='charge-current-min', least_a=p.min_current_a),
                low >= p.min_current_a,
                {dev: uses},
                reason=f'{dev}: {said}, below the least {si(p.min_current_a, "A")} asked',
            )
        )
    return checks


def _input_bound(p):
    """(amps, words) of the power bound from a stated input limit; None without one; a failing check when it is
    stated in part."""
    given = (p.input_limit_a, p.input_max_v, p.battery_min_v)
    if all(v is None for v in given):
        return None
    if any(v is None for v in given) or min(given) <= 0:
        return dict(
            what='input-limit',
            status='fail',
            reason='charge_limits: state input_limit_a=, input_max_v= and battery_min_v= together, each above zero',
        )
    amps = p.input_max_v * p.input_limit_a / p.battery_min_v
    return amps, (
        f'{p.input_max_v:g} V x {si(p.input_limit_a, "A")} / {p.battery_min_v:g} V, conversion losses ignored'
    )


def _bounded_current(graph, p, base, bound, limit):
    """A register-programmed charger without a stated default: its current is bounded by the input limit alone."""
    dev, (high, words) = p.device, bound
    high = float(f'{high:.6g}')
    said = f'{dev}: power-up current not stated; at most {si(high, "A")} by the input limit ({words})'
    checks = [
        judge(
            graph,
            dict(base, current_high_a=high, note=f'{said}, within the pack limit {si(limit, "A")}.'),
            high <= limit,
            {},
            reason=f'{said}, above the pack limit {si(limit, "A")}',
        )
    ]
    if p.min_current_a is not None:
        checks.append(
            missing(
                dict(base, what='charge-current-min', least_a=p.min_current_a),
                (dev, f'{dev}: its least charge current needs its power-up default default_current_a='),
            )
        )
    return checks


def _regulation(graph, p, props, pack):
    dev, limit = p.device, pack['charge_voltage_max_v']
    check = dict(ref=dev, what='regulation', limit_v=limit)
    if props.get('regulation_v') is None or props.get('regulation_tol') is None:
        words = 'its power-up default ' if props['programmed'] == 'registers' else ''
        return missing(check, (dev, f'{dev}: state {words}regulation_v= and regulation_tol= from its datasheet'))
    high = float(f'{props["regulation_v"] * (1 + props["regulation_tol"]):.6g}')
    return judge(
        graph,
        dict(check, regulation_high_v=high),
        high <= limit,
        {dev: ('regulation_v', 'regulation_tol')},
        reason=f'{dev}: regulates the battery up to {high:g} V, above the pack limit {limit:g} V',
    )


def _temperature_sense(graph, p, props, pack):
    """The ts pad on a sensor network where the pack requires temperature-qualified charging."""
    dev, window = p.device, pack['temperature_c']
    check = dict(ref=dev, what='temperature-sense', window_c=window)
    needs = f'the pack may be charged only within {window[0]:g}..{window[1]:g} degC'
    if 'ts' not in props['ports']:
        return [dict(check, status='fail', reason=f'{dev} has no temperature-sense input; {needs}')]
    end = graph.terminal(dev, 'ts')
    if 'node' not in end or end['status'] == 'fail':
        return [end]
    node = end['node']
    if node in graph.rails or end['net'] in (p.return_net, p.supply, p.battery):
        return [
            end,
            dict(
                check, status='fail', reason=f'{dev} ts ({pads_text(end["pads"])}) is tied off to {end["net"]}; {needs}'
            ),
        ]
    if p.sensor is not None:
        far = graph.pin(p.sensor)
        if 'node' not in far:
            return [end, far]
        on = far['node'] == node
        return [
            end,
            far,
            dict(
                check,
                sensor=p.sensor,
                status='pass' if on else 'fail',
                reason=f'{dev} ts is on {end["net"]}, not on {p.sensor} where the pack thermistor comes in; {needs}',
                **({'note': f'{dev} ts senses the pack thermistor at {p.sensor}.'} if on else {}),
            ),
        ]
    sensing = sorted(
        {e.ref for e in graph.elements if e.kind == 'R' and node in (e.a, e.b) and _temperature_dependent(e.value)}
    )
    if sensing:
        return [end, dict(check, sensors=sensing, status='pass', note=f'{dev} ts senses {", ".join(sensing)}.')]
    fixed = sorted({e.ref for e in graph.elements if e.kind == 'R' and node in (e.a, e.b)})
    said = (
        f'only fixed resistors ({", ".join(fixed)}) on {end["net"]}: it is tied off'
        if fixed
        else f'nothing on {end["net"] or "its pad"}'
    )
    return [
        end,
        dict(
            check,
            status='fail',
            reason=f'{dev} ts ({pads_text(end["pads"])}) sees {said}; {needs}: connect a thermistor, or name the '
            "pack's thermistor pin with sensor=",
        ),
    ]


def _temperature_dependent(value):
    """A resistance stated as a behaviour of temperature (thermistor(...), beta(...), a table over temperature_c)."""
    spec = (value.get('behaviours') or {}).get('ohms') or value.get('ohms')
    return isinstance(spec, Mapping) and 'temperature_c' in (spec.get('depends') or ())
