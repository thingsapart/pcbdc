# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Scenarios: what the world outside the board can do to it, and what every IC pin it reaches then sees.

    s = board.circuit.scenarios()
    s.outside('J2.1', 'pack', normal=(6.6, 25.2), absent=None, reversed=-25.2, surge=45.0, reason='6S pack, hand-soldered lead')
    s.outside(['J3.3', 'J3.4'], 'receiver', off=0, drives=(0, 5.25), reason='receiver on its own supply')
    s.supplies('on', {n['5V']: 5.05, n['3V3']: 3.3})       # what the board makes when it runs
    s.supplies('off')                                      # the same nets at 0 V
    s.never({'receiver': 'drives', 'board': 'off'}, reason='the receiver is fed from J3.1 only')

The author states facts: what a contact can be put at, what the board makes, what a pin survives (port limits in
the device model). The voltages follow. Every combination of the states is judged at every pin an outside contact
reaches, and all of it is one row, circuit:scenarios, with a check per pin. Nobody has to think of the pin behind the
divider, or to type in the voltage there.

How a pin is judged, per combination. Drivers are released, so that nothing hides what comes from outside.
  1. Bounds: a node lies between the lowest voltage it can discharge to and the highest that can feed it, through
     resistors, diodes in their direction, switches in either state. When both ends are within the pin's limits, it holds.
  2. Else the DC solution (solve.py), with every switch whose state depends on logic both open and closed.
A tvs with v_clamp to ground limits its own node to v_clamp, and the row names it: whether it carries the current of the
event is not decided here. A pin between its own ground and supply needs no stated limit. A contact nobody described, a
limit the comparison needs and a value the solver lacks leave the pin unverified, with the remedy.

An event is a state that passes: `surge`, and any state in lasts_s={state: seconds}. Where it breaks a limit, the filter at
the pin (filters.py) says how long the pin stays within it, starting from the other states of the same contacts. With
lasts_s the pin is judged where it is when the event is over; without, it fails and the row names the time.

Not covered: anything else in time (overshoot, inductors, filters of several stages), a chip fed through its pins' clamps,
and the switch pins of converters.

Parts
  1. Declaring them: scenarios, Scenarios (outside, supplies, never)
  2. The limits of a pin: PinLimit, judge_pin
  3. The nodes that hang together and what can feed them: Judge
  4. The row and its report section
  5. Which pins the outside reaches, for the coverage: outside_pins, bypasses
"""

from __future__ import annotations

import copy
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from itertools import islice, product
from typing import TYPE_CHECKING, Any, NamedTuple

from pcbdc.board import DesignError
from pcbdc.circuit.contracts import row
from pcbdc.circuit.filters import filter_at, said_time
from pcbdc.circuit.graph import settle, si
from pcbdc.circuit.solve import solve, supplies
from pcbdc.circuit.spec import evaluator, extension, report_section
from pcbdc.project import authored_at

if TYPE_CHECKING:
    from typing import Self

    from pcbdc.board import NetRef, PinRef, Report, RequirementClass
    from pcbdc.circuit.graph import Check, Element, Graph
    from pcbdc.circuit.spec import Spec

KEY, ROW = 'circuit_scenarios', 'circuit:scenarios'
BOARD = 'board'  # the name of the board's own supplies among the outside things
POWER_STATES = ('absent', 'reversed', 'surge')  # what the coverage asks of every power source
EVENT = 'surge'  # the state that passes, whether or not lasts_s says how soon
SLACK_V = 1e-3  # a voltage this close to a limit is at the limit
OFF_V = 0.1  # a supply at or below this is off
COMBINATIONS = 4000  # combinations judged for pins that hang together; more leave them unverified
SWITCHES = 4  # switches of unknown state solved both ways; more leave the pin unverified
UNKNOWN = math.inf

# ---- Part 1: declaring them ----


@extension('scenarios')
def scenarios(scope: Spec, *, reason: str = '', cls: RequirementClass = 'hard') -> Scenarios:
    """The scenarios of a board, once per board; returns the Scenarios that takes the declarations."""
    return Scenarios(scope, reason, cls)


class Scenarios:
    """s.outside, s.supplies and s.never state the facts; each returns the Scenarios. Declarations are held by
    reference until the intent is serialised, so they may come in any order."""

    def __init__(self, scope: Spec, reason: str = '', cls: RequirementClass = 'hard') -> None:
        self._scope, self.data = scope, dict(sources=[], boards={}, never=[])
        text = 'Every IC pin an outside contact reaches stays within its limits in every scenario'
        scope.declare(
            KEY, ROW, cls, text + (f': {reason}' if reason else ''), scenarios=self.data, source=authored_at()
        )

    def outside(
        self,
        contacts: PinRef | Iterable[PinRef],
        name: str,
        *,
        reason: str,
        cannot: Mapping[str, str] | None = None,
        lasts_s: Mapping[str, float] | None = None,
        **states: float | tuple[float, float] | None,
    ) -> Self:
        """What the equipment at these contacts can do: {state: volts, (lowest, highest) or None (not connected)}.
        Contacts declared together are in the same state together. A power source answers absent=, reversed= and
        surge= as well, or says in cannot={state: why} that it does not happen (coverage area source_states).
        lasts_s={state: seconds}: the longest the contacts are at the volts of that state before they are back in one of
        the others."""
        listed = [self._scope.pin(c) for c in ([contacts] if isinstance(contacts, str) else contacts)]
        if not listed or not states or not reason:
            raise DesignError(f'outside {name}: needs contacts, at least one state and reason=')
        if name == BOARD or name in [s['name'] for s in self.data['sources']]:
            raise DesignError(f'outside {name}: the name is taken')
        if not all(isinstance(why, str) and why for why in (cannot or {}).values()) or set(cannot or {}) & set(states):
            raise DesignError(f'outside {name}: cannot= gives a reason for each state that does not happen')
        values = {state: _span(f'outside {name}: {state}', volts) for state, volts in states.items()}
        source = dict(name=name, contacts=listed, states=values, cannot=dict(cannot or {}), reason=reason)
        if lasts_s:
            for state, seconds in lasts_s.items():
                fine = isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 0 < seconds < math.inf
                if values.get(state) is None or not fine:
                    raise DesignError(
                        f'outside {name}: lasts_s gives seconds above 0 for a state with volts, not {state}: {seconds!r}'
                    )
            source['lasts_s'] = {state: float(seconds) for state, seconds in lasts_s.items()}
        self.data['sources'].append(source)
        return self

    def supplies(self, state: str, rails: Mapping[NetRef, float | tuple[float, float] | None] | None = None) -> Self:
        """The nets the board supplies itself and their volts in one of its states; a net at None is not driven then.
        Without rails: every net the other states name is at 0 V. A net something outside drives as well has this
        voltage while that is not connected. A supply left out here (the net behind an input diode) is solved from the
        outside contacts."""
        if state in self.data['boards']:
            raise DesignError(f'supplies {state}: declared twice')
        found = None
        if rails is not None:
            found = {self._scope.net(net): _span(f'supplies {state}', volts) for net, volts in rails.items()}
            for net in found:
                self._scope.rail(net, 'supply')
        self.data['boards'][state] = found
        return self

    def never(self, states: Mapping[str, str], *, reason: str) -> Self:
        """A combination that cannot happen, {name: state} with 'board' for the supplies, and why. It is left out, and
        the row repeats the reason: it is the author's word."""
        if not states or not reason:
            raise DesignError('never needs the states that do not meet and reason=')
        self.data['never'].append(dict(states=dict(states), reason=reason))
        return self


def _span(what, volts):
    if volts is None:
        return None
    pair = list(volts) if isinstance(volts, (list, tuple)) else [volts, volts]
    if len(pair) != 2 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in pair) or pair[0] > pair[1]:
        raise DesignError(f'{what} is volts, (lowest, highest) or None, not {volts!r}')
    return [float(v) for v in pair]


# ---- Part 2: the limits of a pin ----


class PinLimit(NamedTuple):
    """One comparison of a pin's voltage. kind: below, above, unpowered (what went wrong), missing (a limit is not
    stated) or ok; over: volts beyond the limit; said: the limit in words; uses: the port limits read."""

    kind: str
    over: float = 0.0
    said: str = ''
    uses: tuple[str, ...] = ()


def judge_pin(limits: Mapping[str, Any] | None, low: float, high: float, supplies: Iterable[float] = ()) -> PinLimit:
    """A pin that sees low..high volts against its port limits. supplies: the volts of its own supply; none for a supply
    pin, several where the model does not say which one counts, and then all of them have to agree."""
    if limits is None:
        fine = low >= -SLACK_V and high <= SLACK_V
        return PinLimit('ok') if fine else PinLimit('missing', max(high, -low), 'a port for this pad, with its limits,')
    found = [_against(limits, low, high, supply) for supply in dict.fromkeys(supplies)] or [
        _against(limits, low, high, None)
    ]
    if len({(f.kind == 'ok', f.kind == 'missing') for f in found}) > 1:
        return PinLimit('missing', high, 'supply= (the supply port its limits refer to)')
    return max(found, key=lambda f: f.over)


def _against(limits, low, high, supply):
    if low < -SLACK_V:
        if limits.get('abs_min') is None:
            return PinLimit('missing', -low, 'abs_min= (the lowest voltage the pin survives)')
        if low < limits['abs_min'] - SLACK_V:
            return PinLimit('below', limits['abs_min'] - low, f'{limits["abs_min"]:g} V', ('abs_min',))
    read = ('abs_min',) if low < -SLACK_V else ()
    if high <= SLACK_V:
        return PinLimit('ok', uses=read)
    stated = {
        k: limits[k] for k in ('abs_max', 'abs_max_over_supply', 'abs_max_unpowered') if limits.get(k) is not None
    }
    off = supply is not None and supply <= OFF_V
    tops = {}
    if off and 'abs_max_unpowered' in stated:  # stated for this very case: it stands above 'supply + 0.5 V'
        tops['abs_max_unpowered'] = stated['abs_max_unpowered']
    elif supply is not None and 'abs_max_over_supply' in stated:
        tops['abs_max_over_supply'] = supply + stated['abs_max_over_supply']
    if 'abs_max' in stated and not off:
        tops['abs_max'] = stated['abs_max']
    if off and not tops:
        return PinLimit(
            'missing', high, 'abs_max_unpowered= or abs_max_over_supply= (what the pin takes while its supply is off)'
        )
    if not tops:
        if supply is not None and high <= supply + SLACK_V:
            return PinLimit('ok', uses=read)
        return PinLimit('missing', high, 'abs_max= or abs_max_over_supply=')
    name = min(tops, key=tops.get)
    if high <= tops[name] + SLACK_V:
        return PinLimit('ok', uses=(*read, name))
    return PinLimit('unpowered' if off else 'above', high - tops[name], f'{tops[name]:.4g} V', (name,))


# ---- Part 3: the nodes that hang together and what can feed them ----


class _Pin(NamedTuple):
    ref: str
    role: str
    node: str
    limits: dict | None  # None: the device model has no port for this pad
    supplies: tuple[str, ...]  # the nodes of its supply port, or of every one where the model does not say which

    @property
    def name(self):
        return f'{self.ref}.{self.role}'


def _limits(graph, element, role):
    """The port limits of a pin; the input of a regulator takes its input_max_v where no abs_max is stated."""
    device, limits = graph.device(element.ref)[1], element.value
    if role == 'vin' and limits.get('abs_max') is None and device.props.get('input_max_v') is not None:
        return dict(limits, abs_max=device.props['input_max_v'])
    return limits


def _pins(graph):
    """Every pin that has limits to keep: the ports of ICs on a net, without grounds and the switch pins of converters,
    and the pads of an IC its model leaves out."""
    found = []
    for ref, device in graph.devices.items():
        modelled = {pad for member in device.members().values() for pads in member.roles.values() for pad in pads}
        for pad, node in graph.parts[ref]['pads'].items() if 'ports' in device.props else ():
            if pad not in modelled and node not in graph.private and graph.rails.get(node) != 'ground':
                found.append(_Pin(ref, pad, node, None, ()))
    for e in graph.elements:
        if e.kind != 'PORT' or e.value['character'] in ('ground', 'nc', 'contact') or e.a in graph.private:
            continue
        role = graph.role(e)
        if graph.device(e.ref)[1].kind == 'switching_supply' and role == 'sw':
            continue
        found.append(_Pin(e.ref, role, e.a, _limits(graph, e, role), _references(graph, e)[0]))
    return found


def _references(graph, element):
    """(supply nodes, ground nodes) the levels of a port may refer to: the one its supply= names or the model's only
    one, else every one of the part; none for a supply port."""
    if element.value['character'] == 'supply':
        return (), ()
    part, device = graph.device(element.ref)
    every = lambda character: tuple(dict.fromkeys(
        graph.parts[part]['pads'][pads[0]]
        for name, pads in device.roles.items()
        if device.props['ports'][name]['character'] == character and graph.parts[part]['pads'].get(pads[0]) not in (None, *graph.private)
    ))  # fmt: skip
    high, low = supplies(graph, element)
    return (high,) if high else every('supply'), (low,) if low else every('ground')


def _contacts(graph):
    """{node: 'J1.3'} of the contacts of connector models, grounds left out."""
    found = {}
    for ref, device in graph.devices.items():
        for role, pads in device.roles.items() if device.kind == 'connector' else ():
            node = graph.parts[ref]['pads'].get(str(pads[0]))
            if node is not None and node not in graph.private and graph.rails.get(node) != 'ground':
                found.setdefault(node, f'{ref}.{role}')
    return found


def _flows(graph):
    """(from, to) for each way current can take between two nodes, whatever the state of switches: a diode in its
    direction, one that also conducts in reverse both ways."""
    found = []
    for e in graph.elements:
        if e.kind in ('R', 'MATE', 'SW'):
            found += [(e.a, e.b), (e.b, e.a)]
        elif e.kind == 'D':
            style = graph.device(e.ref)[1].props.get('style')
            found += [(e.a, e.b)] + ([(e.b, e.a)] if style in ('tvs', 'zener') else [])
        elif e.kind == 'PORT' and e.value['character'] not in ('ground', 'nc', 'contact', 'supply'):
            high, low = _references(graph, e)
            found += [(node, e.a) for node in high] + [(e.a, node) for node in low]
    return found + [(a, k) for _, _, a, k in graph._idle]  # a converter's body diode its model says nothing about


def _clamps(graph):
    """{node: (volts, REF)} of each tvs from a node to a ground."""
    found = {}
    for e in graph.elements:
        props = graph.device(e.ref)[1].props if e.kind == 'D' else {}
        if props.get('style') == 'tvs' and props.get('v_clamp') is not None and graph.rails.get(e.a) == 'ground':
            found[e.b] = min((props['v_clamp'], e.ref), found.get(e.b, (UNKNOWN, '')))
    return found


class Judge:
    """The pins of one board in all its scenarios. checks(): one per pin, after one that says what was looked at."""

    def __init__(self, graph: Graph, data: Mapping[str, Any]) -> None:
        self.graph, self.never, self.problems = graph, data['never'], []
        self.flows, self.clamps, self.clamped = _flows(graph), _clamps(graph), {}
        self.filtered, self.rests = (
            {},
            {},
        )  # {pin name: (volts, words) of its filter}, {(pin name, given volts): _settled}
        self.bare = copy.copy(graph)  # for the solver: a supply no scenario gives is solved, not asked for
        self.bare.rails = {}
        self.grounds = {node for node, kind in graph.rails.items() if kind == 'ground'}
        self.sources = {s['name']: s for s in data['sources']}
        self.at = defaultdict(set)  # {source name: nodes}
        for name, source in self.sources.items():
            for contact in source['contacts']:
                found = graph.pin(contact)
                if found['status'] == 'fail' or not found.get('net'):
                    reason = found.get('reason') or f'outside {name}: {contact} is on no net'
                    self.problems.append(dict(found, status='fail', reason=reason))
                else:
                    self.at[name].add(found['node'])
        self.boards = self._boards(data['boards'])
        self.made = {net for rails in self.boards.values() for net in rails}
        self.driven = set().union(*self.at.values())
        for name, nodes in self.at.items():
            for other in [o for o in self.at if o > name and nodes & self.at[o]]:
                self._problem(
                    f'{", ".join(sorted(nodes & self.at[other]))} is given twice, by outside {name} and {other}'
                )
        known = {**{name: set(s['states']) for name, s in self.sources.items()}, BOARD: set(self.boards)}
        for item in self.never:
            for name, state in item['states'].items():
                if state not in known.get(name, ()):
                    self._problem(f'never names {name} {state}, which no scenario declares')

    def _problem(self, reason):
        self.problems.append(dict(what='scenario', status='fail', reason=reason))

    def _boards(self, declared):
        nets = dict.fromkeys(net for rails in declared.values() for net in rails or ())
        for state, rails in declared.items():
            for net in nets if rails is not None else ():
                if net not in rails:
                    self._problem(
                        f'supplies {state} does not say what {net} is: give its volts, or None when nothing drives it'
                    )
        return {state: dict.fromkeys(nets, [0.0, 0.0]) if rails is None else rails for state, rails in declared.items()} \
            or {'as solved': {}}  # fmt: skip

    def checks(self) -> list[Check]:
        if self.problems:
            return self.problems
        pins, contacts = defaultdict(list), _contacts(self.graph)
        for pin in _pins(self.graph):
            if pin.node not in self.made - self.driven:
                pins[pin.node].append(pin)
        given = self.driven | self.made | self.grounds
        found, count = [], 0
        for nodes in self._clusters():
            here = [pin for node in sorted(nodes) for pin in pins.get(node, ())]
            edge = nodes | {b for a, b in self.flows if a in nodes} | {a for a, b in self.flows if b in nodes}
            sources = sorted(name for name, at in self.at.items() if at & edge)
            open_ends = {node: contacts[node] for node in sorted(nodes - given) if node in contacts}
            if here and (sources or open_ends or self._blind(nodes)):
                combinations = list(islice(self._combinations(sources, edge), COMBINATIONS + 1))
                count += len(combinations)
                if len(combinations) > COMBINATIONS:
                    found += [self._too_many(pin, sources) for pin in here]
                else:
                    found += self._cluster(here, nodes, open_ends, combinations, (sources, edge))
        said = f'{len(found)} IC pins judged, {count} combinations of states'
        said += ''.join(f'; {ref} holds {node} at {volts:g} V, at its rated pulse current'
                        for node, (volts, ref) in sorted(self.clamped.items()))  # fmt: skip
        said += ''.join(f'; {words}' for _, (_, words) in sorted(self.filtered.items()))
        said += ''.join(f'; left out: {_states(item["states"])} ({item["reason"]})' for item in self.never)
        lead = dict(
            what='scenarios',
            combinations=count,
            clamps=sorted(ref for _, ref in self.clamped.values()),
            note=said + '.',
        )
        if not self.sources:
            lead['reason'] = ("nothing outside is described: s.outside('REF.PIN', NAME, STATE=volts, reason=...) for every "
                              'connector contact')  # fmt: skip
        return [
            dict(lead, status='pass' if self.sources else 'unverified'),
            *sorted(found, key=lambda c: (c['ref'], c['port'])),
        ]

    def _too_many(self, pin, sources):
        reason = (f'{pin.name} ({pin.node}) hangs together with {", ".join(sources)}: more than {COMBINATIONS} combinations. Declare '
                  'contacts of one piece of equipment in one outside(...), or give the rail between them in supplies')  # fmt: skip
        return dict(what='pin', ref=pin.ref, port=pin.name, net=pin.node, volts=None, combinations=0, answered=False,
                    status='unverified', reason=reason)  # fmt: skip

    def _clusters(self):
        """The nodes that hang together besides those every scenario gives a voltage; such a node is one of its own."""
        fixed = self.grounds | {net for net in self.made if all(rails[net] for rails in self.boards.values())}
        fixed |= {n for name, at in self.at.items() if all(self.sources[name]['states'].values()) for n in at}
        joined = defaultdict(set)
        for a, b in self.flows:
            if a not in fixed and b not in fixed:
                joined[a].add(b)
                joined[b].add(a)
        seen, found = set(), []
        for start in sorted(node for node in self.graph.nodes if node not in self.grounds):
            if start in seen:
                continue
            group, queue = {start}, [start]
            while queue:
                for other in joined[queue.pop()] - group:
                    group.add(other)
                    queue.append(other)
            seen |= group
            found.append(group)
        return found

    def _combinations(self, sources, edge):
        """(states {name: state}, volts {node: V} that are given) of each combination, at both ends of every range."""
        names, every = [*sources, BOARD], [list(self.sources[s]['states']) for s in sources] + [list(self.boards)]
        for chosen in product(*every):
            states = dict(zip(names, chosen))
            for given in self._given(states, sources, edge):
                yield states, given

    def _given(self, states, sources, edge):
        """The volts one combination of states gives, at both ends of every range; nothing for one that cannot happen."""
        if any(all(states.get(n) == s for n, s in item['states'].items()) for item in self.never):
            return
        spans = [(tuple(self.at[s]), span) for s in sources if (span := self.sources[s]['states'][states[s]])]
        outside, rails = {node for nodes, _ in spans for node in nodes}, self.boards[states[BOARD]]
        spans += [((n,), rails[n]) for n in rails if n in edge and rails[n] and n not in outside]
        for ends in product(*(sorted({*span}) for _, span in spans)):
            volts = {node: v for (nodes, _), v in zip(spans, ends) for node in nodes}
            yield {**dict.fromkeys(self.grounds, 0.0), **volts}

    def _bounds(self, nodes, given, open_ends):
        """({node: highest}, {node: lowest}) that can feed or drain each node; +-UNKNOWN from a contact nobody described.
        A node nothing feeds has -UNKNOWN as its highest, one nothing drains UNKNOWN as its lowest."""
        top, floor = dict.fromkeys(nodes, -UNKNOWN), dict.fromkeys(nodes, UNKNOWN)
        for node in open_ends:
            top[node], floor[node] = UNKNOWN, -UNKNOWN
        top.update(given)
        floor.update(given)
        flows, moved = [(a, b) for a, b in self.flows if a in top and b in top], True
        while moved:
            moved = False
            for a, b in flows:
                if b not in given:
                    high = min(top[a], self.clamps.get(b, (UNKNOWN,))[0])
                    if high > top[b]:
                        top[b], moved = high, True
                if a not in given and floor[b] < floor[a]:
                    floor[a], moved = floor[b], True
        for node in nodes:
            if node not in given and node in self.clamps and top[node] == self.clamps[node][0]:
                self.clamped[node] = self.clamps[node]
        return top, floor

    def _blind(self, nodes):
        """One claim per fitted part without a model on these nodes: a connector or a chip that could put anything there."""
        described = {contact.rpartition('.')[0] for source in self.sources.values() for contact in source['contacts']}
        return [
            self.graph.claim(ref)
            for ref, part in self.graph.parts.items()
            if part['populated'] and ref not in self.graph.devices and not self.graph.inert(ref) and ref not in described
            and nodes & set(part['pads'].values())
        ]  # fmt: skip

    def _cluster(self, pins, nodes, open_ends, combinations, around):
        """The checks of the pins on nodes that hang together. around: the outside sources and the nodes at their edge."""
        blind = self._blind(nodes)
        verdicts = {pin.name: _Verdict(pin) for pin in pins}
        unsaid = [
            dict(ref=ref, reason=f'{node} is made by {ref}: give its volts in s.supplies(STATE, ...), None where nothing drives it')
            for ref, device in self.graph.devices.items()
            if device.kind in ('linear_supply', 'switching_supply', 'regulator') and 'out' in device.roles
            and (node := self.graph.parts[ref]['pads'].get(device.roles['out'][0])) in nodes - self.made
        ]  # fmt: skip
        for verdict in verdicts.values():
            verdict.gaps.update({gap['reason']: gap for gap in unsaid})
        for states, given in combinations:
            top, floor = self._bounds(nodes, given, open_ends)
            for pin in pins:
                high, low = top[pin.node], floor[pin.node]
                verdict, solved = verdicts[pin.name], None
                if high == -UNKNOWN:
                    high = low if low != UNKNOWN else 0.0  # nothing feeds it: it rests where it drains to
                low = min(low, high)
                if UNKNOWN in (high, -low):
                    found = [(low, high, PinLimit('contact'))]
                else:
                    found = [
                        (low, high, judge_pin(pin.limits, low, high, [given.get(node, 0.0) for node in pin.supplies]))
                    ]
                    free = {pin.node, *pin.supplies} - given.keys()
                    if (
                        found[0][2].kind != 'ok'
                        and free
                        and pin.limits
                        and not self._own_supply(pin, nodes, given, low, high)
                    ):
                        solved = self._solve(pin, nodes, given, low, high)
                        if any(limit.kind != 'ok' for _, _, limit in solved['found']):
                            self._in_time(pin, nodes, states, given, around, solved)
                        found = solved['found']
                    elif found[0][2].kind != 'ok' and free and pin.limits:
                        found = [(low, high, PinLimit('ok'))]
                verdict.add(states, found, solved, given)
        return [verdicts[pin.name].check(self.graph, open_ends, blind) for pin in pins]

    def _own_supply(self, pin, nodes, given, low, high):
        """Whether nothing but the pin's own supply can feed it (an enable pin pulled up to the input): it then never
        rises above that supply, whatever the supply is at, and only a fixed abs_max is left to compare."""
        if len(pin.supplies) != 1 or low < -SLACK_V or high > pin.limits.get('abs_max', UNKNOWN) + SLACK_V:
            return False
        without, _ = self._bounds(nodes, {**given, pin.supplies[0]: 0.0}, {})
        return without[pin.node] <= SLACK_V

    def _solve(self, pin, nodes, given, low, high):
        """The pin's voltage and its supply's in the DC solution: {found: [(low, high, PinLimit)], gaps, claims}. It is held
        within the bounds: the leakage the solver draws out of a net cannot take it below what drains it."""
        graph, asked = (
            self.graph,
            list(dict.fromkeys((pin.node, *(node for node in pin.supplies if node not in given)))),
        )
        ports = {
            f'{e.ref}.{graph.role(e)}': 'released'
            for e in graph.elements
            if e.kind == 'PORT' and e.a in nodes and e.value['character'] not in ('supply', 'ground', 'nc', 'contact')
        }
        loose = sorted({graph.device(e.ref)[0] for e in graph.elements
                        if e.kind == 'SW' and e.control['by'] in ('level', 'manual') and {e.a, e.b} & nodes})  # fmt: skip
        out = dict(found=[], gaps=[], claims=[])
        if len(loose) > SWITCHES:
            reason = f'{pin.name}: {len(loose)} switches of unknown state reach it ({", ".join(loose)}): more than are solved'
            out['gaps'].append(dict(ref=pin.ref, reason=reason))
            return out
        for ref, kind, a, k in graph._idle:
            if {a, k} & nodes:
                reason = f'{ref}: body_diode is not stated: state body_diode=True or False in {kind}(...)'
                out['gaps'].append(dict(ref=ref, reason=reason))
        for settings in product(('off', 'on'), repeat=len(loose)):
            rails = {node: [volts, 0.0] for node, volts in given.items()}
            mode = dict(name='scenario', rails=rails, ports=ports, states=dict(zip(loose, settings)))
            while True:
                solution = solve(self.bare, mode, nodes=asked, thevenin=True)
                held = {node: limit for node, limit in self.clamps.items()
                        if node not in rails and solution['nodes'].get(node, [0, 0])[1] > limit[0]}  # fmt: skip
                if not held:
                    break
                self.clamped.update(held)
                rails.update({node: [volts, 0.0] for node, (volts, _) in held.items()})
            out['gaps'] += [dict(ref=(g['parts'] or [pin.ref])[0], reason=g['reason']) for g in solution['gaps']]
            out['claims'] += [c for c in solution['claims']
                              if getattr(self.graph.devices.get(c['ref']), 'kind', None) != 'connector']  # fmt: skip
            for sample in solution['samples']:
                volts = min(max(sample['volts'].get(pin.node, 0.0), low), high)  # floating: nothing outside holds it
                own = [given.get(node, sample['volts'].get(node, 0.0)) for node in pin.supplies]
                limit = judge_pin(pin.limits, volts, volts, own)
                out['found'].append((volts, volts, _through_clamps(pin.limits, limit, sample['ohms'].get(pin.node))))
        return out

    def _in_time(self, pin, nodes, states, given, around, solved):
        """An event that breaks a limit in the DC solution, seen through the filter at the pin. Adds to `solved` how long
        the pin keeps within it (holds) or why that is not known (unfiltered); where the event states how long it lasts,
        judges the pin where it is by then."""
        lasting = {name: self.sources[name].get('lasts_s', {}).get(states[name]) for name in around[0]
                   if states[name] == EVENT or states[name] in self.sources[name].get('lasts_s', {})}  # fmt: skip
        if not lasting:
            return
        seconds = sum(lasting.values()) if None not in lasting.values() else None  # several may follow each other
        moved = set().union(*(self.at[name] for name in lasting))
        known, holds = filter_at(self.graph, pin.node, given), []
        if not isinstance(known, str) and any(node not in given or node in moved for node in pin.supplies):
            known = f'the supply of {pin.name} moves as well'
        for i, (_, end, limit) in enumerate(solved['found']):
            if limit.kind == 'ok' or isinstance(known, str):
                continue
            up = not (limit.kind == 'below' or (limit.kind == 'missing' and end < 0))
            start = self._rest(pin, nodes, states, given, around, lasting, moved, up)
            if start is None or (end <= start if up else end >= start):
                known = f'the other states of {", ".join(lasting)} do not say where {pin.name} starts from'
                continue
            time = known.time_to(start, end, end - limit.over if up else end + limit.over)
            if limit.kind != 'missing' and time > 0:  # 0: beyond the limit before the event, which is judged there
                holds.append((time, limit, states, known, bool(known.gaps(self.graph))))
            if seconds is not None:
                volts = known.volts_after(start, end, seconds)
                after = judge_pin(pin.limits, volts, volts, [given[node] for node in pin.supplies])
                solved['found'][i] = (volts, volts, after)
                if after.kind == 'ok':
                    solved['claims'] += known.claims(self.graph)
                    solved['gaps'] += known.gaps(self.graph)
                    self._note_filter(pin, volts, known, states, seconds)
        solved['holds'] = holds
        if seconds is not None and isinstance(known, str):
            solved['unfiltered'] = known

    def _note_filter(self, pin, volts, known, states, seconds):
        """For the row: the furthest a pin gets in an event that passes only because it is over in time."""
        if pin.name not in self.filtered or abs(volts) > abs(self.filtered[pin.name][0]):
            words = f'{pin.name} gets no further than {volts:.3g} V behind {", ".join(known.capacitors)}, {_states(states)}, '
            self.filtered[pin.name] = volts, words + f'over after {si(seconds, "s")}'

    def _rest(self, pin, nodes, states, given, around, events, moved, up):
        """Where the pin is before the events, at its closest to the limit: the DC solution with the sources of the events in
        each of their other states and all else the same. A state without a solution does not matter when its contacts are
        nowhere closer to the event than in one that has one. None when the start is not known, or when an event does not
        move its contacts the way the pin goes."""
        others = [[s for s in self.sources[name]['states'] if s != EVENT and s not in self.sources[name].get('lasts_s', {})]
                  for name in events]  # fmt: skip
        found, unknown = [], []  # (volts, {contact: the furthest it can be at})
        for chosen in product(*others):
            for start in self._given({**states, **dict(zip(events, chosen))}, *around):
                if any(start.get(node) != volts for node, volts in given.items() if node not in moved):
                    continue
                key = (pin.name, frozenset(start.items()))
                if key not in self.rests:
                    self.rests[key] = self._settled(pin, nodes, start)
                volts, top, floor = self.rests[key]
                at = {n: top[n] if up else -floor[n] for n in moved if n in top}
                if any(v > (given[n] if up else -given[n]) for n, v in at.items()):
                    return None
                (found if volts else unknown).append((volts, at))
        if not found or not all(
            any(all(v <= other[n] for n, v in at.items()) for _, other in found) for _, at in unknown
        ):
            return None
        return (max if up else min)(v for volts, _ in found for v in volts)

    def _settled(self, pin, nodes, given):
        """(volts of the pin in every DC solution or [] when one is not known, highest, lowest of each node)."""
        top, floor = self._bounds(nodes, given, {})
        high, low = top[pin.node], floor[pin.node]
        if high == -UNKNOWN:
            high = low if low != UNKNOWN else 0.0
        solved = self._solve(pin, nodes, given, min(low, high), high)
        return ([] if solved['gaps'] else [volts for volts, _, _ in solved['found']]), top, floor


def _through_clamps(limits, limit, ohms):
    """A pin beyond its voltage limits is within its ratings while the current the network can push through its clamp
    diodes stays below the port's stated clamp_ma."""
    allowed = limits.get('clamp_ma')
    if limit.kind != 'ok' and allowed is not None and ohms and limit.over / ohms * 1e3 <= allowed:  # missing: from 0 V
        return PinLimit('ok', uses=(*limit.uses, 'clamp_ma'))
    return limit


# ---- Part 4: the row and its report section ----

_WRONG = dict(below='below its', above='above its', unpowered='with its own supply off, above its')


class _Verdict:
    """What the combinations found at one pin: its range, the worst excess of each kind, and what is missing."""

    def __init__(self, pin):
        self.pin, self.range, self.count = pin, [UNKNOWN, -UNKNOWN], 0
        self.wrong, self.failing, self.missing, self.gaps, self.claims, self.uses = {}, 0, {}, {}, [], set()
        self.contact, self.holds, self.unfiltered = False, None, ''

    def add(self, states, found, solved, given):
        self.count += 1
        failed = False
        for gap in solved['gaps'] if solved else ():
            self.gaps.setdefault(gap['reason'], gap)
        self.claims += solved['claims'] if solved else ()
        for held in solved.get('holds', ()) if solved else ():
            self.holds = min(self.holds or held, held, key=lambda h: h[0])
        self.unfiltered = self.unfiltered or (solved or {}).get('unfiltered', '')
        for low, high, limit in found:
            self.uses.update(limit.uses)
            if limit.kind == 'contact':
                self.contact = True
                continue
            self.range = [min(self.range[0], low), max(self.range[1], high)]
            if limit.kind == 'missing':
                worst = self.missing.get(limit.said)
                if worst is None or limit.over > worst[0]:
                    self.missing[limit.said] = (limit.over, low if 'abs_min' in limit.said else high, states)
            elif limit.kind != 'ok':
                failed = True
                worst = self.wrong.get(limit.kind)
                if worst is None or limit.over > worst[0]:
                    self.wrong[limit.kind] = (limit.over, low if limit.kind == 'below' else high, limit, states)
        self.failing += failed

    def check(self, graph, open_ends, blind):
        pin = self.pin
        end = graph.terminal(pin.ref, pin.role)
        here = f'{pin.name} ({pin.node})'
        volts = None if self.range[0] == UNKNOWN else [round(v, 4) for v in self.range]
        check = dict(what='pin', ref=pin.ref, port=pin.name, net=pin.node, volts=volts, combinations=self.count)
        if self.wrong:
            said = [
                f'{here} is at {volts:.3g} V {_WRONG[kind]} {limit.said}, {_states(states)}'
                for kind, (_, volts, limit, states) in self.wrong.items()
            ]
            reason = '; '.join(said) + f' (fails in {self.failing} of {self.count} combinations)'
            reason += ''.join(f'; not judged: {volts:.3g} V, {_states(states)}, state {name}'
                              for name, (_, volts, states) in self.missing.items())  # fmt: skip
            reason += self._in_time()
            if self.holds:
                check['holds'] = dict(seconds=float(f'{self.holds[0]:.4g}'), states=self.holds[2])
            return dict(check, status='fail', answered=not self.missing, failing=self.failing, reason=reason)
        part, gaps = graph.device(pin.ref)[0], [*self.gaps.values()]
        gaps += [
            dict(ref=part, reason=f'{here} is at {volts:.3g} V, {_states(states)}: state {name} in port(...) of the '
                 f'device model of {part}')
            for name, (_, volts, states) in self.missing.items()
        ]  # fmt: skip
        if self.contact:
            node, contact = next(iter(open_ends.items()))
            gaps.append(dict(ref=contact.rpartition('.')[0], reason=f'nothing says what the equipment at {", ".join(open_ends.values())} '
                             f"does: s.outside('{contact}', NAME, STATE=volts, reason=...)"))  # fmt: skip
        claims = [*([graph.claim(part, 'electrical', sorted(self.uses))] if self.uses else ()), *self.claims, *blind]
        claims += [u for u in end.get('unverified', ())]
        return settle(
            dict(check, answered=not gaps and not blind),
            [dict(c, status=c.get('status', 'unverified')) for c in claims],
            gaps,
        )

    def _in_time(self):
        """The words for how long the filter at the pin keeps it within its limit in an event."""
        said = f'; lasts_s does not help: {self.unfiltered}' if self.unfiltered else ''
        if self.holds:
            seconds, limit, states, known, untold = self.holds
            side = 'above' if limit.kind == 'below' else 'below'
            parts = ', '.join(known.capacitors) + (' (tol= not stated)' if untold else '')
            said += (f'; {parts} keeps it {side} {limit.said} for the first {said_time(seconds)} of '
                     f'{_states(states)}: if that is over sooner, state it with lasts_s= in outside')  # fmt: skip
        return said


def _states(states):
    return ', '.join(f'{name} {state}' for name, state in states.items())


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """The row circuit:scenarios: one check per pin, {port, net, volts [lowest, highest], combinations, answered}."""
    return [
        row(
            graph,
            item['id'],
            Judge(graph, item['scenarios']).checks(),
            scenarios=item['scenarios'],
            source=item['source'],
        )
        for item in items
    ]


def pin_checks(rows: Iterable[Report]) -> list[Check]:
    """The checks per pin among a board's rows. volts are bounds where those settle the pin, else the DC solution."""
    return [c for r in rows if r['id'] == ROW for c in r['evidence']['checks'] if c['what'] == 'pin']


@report_section('scenarios')
def section(subject: object, rows: Iterable[Report]) -> list[Report] | None:
    """Per pin: the range of volts over every combination, and the status."""
    return [
        dict(pin=c['port'], net=c['net'], status=c['status'], combinations=c['combinations'],
             volts='unknown' if c['volts'] is None else '{:.3g} to {:.3g}'.format(*c['volts']))
        for c in pin_checks(rows)
    ] or None  # fmt: skip


# ---- Part 5: which pins the outside reaches, for the coverage ----


def _beyond(graph, start, stop, first=None):
    """The nodes reached from a net through parts that are no IC, not past a rail or a net in `stop`. first: only by
    way of this part."""
    ways = defaultdict(set)
    for e in graph.elements:
        if e.kind in ('R', 'D', 'SW', 'MATE') and 'ports' not in (
            graph.device(e.ref)[1].props if e.kind != 'MATE' else {}
        ):
            ways[e.a].add((e.b, graph.device(e.ref)[0]))
            ways[e.b].add((e.a, graph.device(e.ref)[0]))
    seen = {start}
    queue = [node for node, ref in ways[start] if first in (None, ref)]
    while queue:
        node = queue.pop()
        if node in seen or graph.rails.get(node) == 'ground':
            continue
        seen.add(node)
        if node not in graph.rails and node not in stop:
            queue += [other for other, _ in ways[node]]
    return seen


def outside_pins(graph: Graph, made: Iterable[str] = ()) -> list[str]:
    """'REF.PORT' of every IC pin a connector contact reaches, directly or through resistors, diodes and switches. made:
    the nets the board supplies itself (Scenarios.supplies), whose pins are not judged."""
    made, reached = set(made), set()
    for node in _contacts(graph):
        reached |= _beyond(graph, node, made)
    return sorted({pin.name for pin in _pins(graph) if pin.node in reached - made})


def bypasses(graph: Graph, net: str, device: str) -> dict[str, list[str]]:
    """{REF: the IC pins behind it} of the parts on a net ahead of the part that protects it, connectors and parts that
    carry no current left out: what an event at the net reaches without passing the protection."""
    pins, found = _pins(graph), {}
    for ref, _ in graph.pads_on(net):
        part = graph.devices.get(ref)
        if ref == device or graph.inert(ref) or (part is not None and part.kind == 'connector'):
            continue
        behind = _beyond(graph, net, (), ref) - {net}
        found[ref] = sorted(
            {p.name for p in pins if p.node in behind or (p.node == net and graph.device(p.ref)[0] == ref)}
        )
    return found
