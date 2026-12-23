# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The filter at a pin: how long a capacitor keeps the pin from following an event on the other side of its resistors.

    found = filter_at(graph, 'VBAT_SENSE', given)        # a Filter, or the reason why there is none to rely on
    found.time_to(2.29, 4.13, 3.8)                       # seconds until the pin is at 3.8 V, on its way to 4.13 V
    found.volts_after(2.29, 4.13, 50e-6)                 # where it is after 50 us

The DC solution says where a pin ends up when an event lasts for ever. Behind 100k and 100 nF it takes a millisecond to
get there, and a spike of 50 us is over long before. scenarios.py asks here once the DC solution breaks a limit; nothing
here can make a pin worse than that solution, and nothing is simulated.

The law is one exponential, from the start towards the DC solution, with the resistors at the pin in parallel and the
capacitors at the pin, all at their low ends. It is never slower than the board. While the pin moves towards its end, so
does every node behind its resistors, and none is past its own end; so the current into the capacitor is at most what
those ends drive through the resistors at the pin. That holds with diodes further back, and needs

  - nothing but resistors, capacitors to ground and IC pins at the pin's net;
  - no other capacitor, inductor or switch in what hangs together with it, up to the nets whose voltage is given. A second
    capacitor stays charged when the event is over and goes on feeding the pin; an inductor or a capacitor between two
    nets can carry it past its end; a switch may still be in the state it had before.

Everything else gets the reason in words, and the DC solution stands. Capacitors are taken as ideal: their series
resistance, small against the resistors of a filter, is left out, and so are the picofarads of pins and junctions. Events
that follow each other before the capacitor has recovered are not covered.

Parts
  1. The time law: Filter
  2. Finding the filter at a net: filter_at
"""

from __future__ import annotations

import math
from collections.abc import Collection
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from pcbdc.circuit.graph import Check, Element, Graph

# ---- Part 1: the time law ----


class Filter(NamedTuple):
    """The resistors at a net, in parallel, and its capacitors to ground, each at the low end of its tolerance."""

    ohms: float
    farads: float
    resistors: tuple[str, ...]
    capacitors: tuple[str, ...]

    @property
    def tau(self) -> float:
        """The time constant in seconds."""
        return self.ohms * self.farads

    def volts_after(self, start: float, end: float, seconds: float) -> float:
        """Where the net is that long after it left `start` for `end`."""
        return end + (start - end) * math.exp(-seconds / self.tau)

    def time_to(self, start: float, end: float, volts: float) -> float:
        """Seconds until the net is at `volts`: 0 when it starts there or beyond, inf when it never gets there."""
        if (volts - start) * (end - start) <= 0:
            return 0.0
        return (
            math.inf if abs(volts - start) >= abs(end - start) else self.tau * math.log((end - start) / (end - volts))
        )

    def claims(self, graph: Graph) -> list[Check]:
        """What a verdict that relies on this rests on: the stated values of its parts."""
        found = []
        for ref in (*self.resistors, *self.capacitors):
            stated = graph.device(ref)[1].props.keys() & {'ohms', 'farads', 'tol', 'derating'}
            found.append(graph.claim(ref, 'electrical' if stated else 'pads', sorted(stated) or None))
        return found

    def gaps(self, graph: Graph) -> list[Check]:
        """The capacitors without a tolerance: a delay that decides a verdict needs one."""
        return [
            dict(ref=graph.device(ref)[0], reason=f'{ref} decides how fast the pin follows: state tol= (and derating=, the '
                 'share lost at its voltage) in capacitor(...)')
            for ref in self.capacitors
            if graph.device(ref)[1].props.get('tol') is None
        ]  # fmt: skip


def said_time(seconds: float) -> str:
    """Two digits, rounded down: 0.0013925 -> '1.3 ms'."""
    if not 0 < seconds < math.inf:
        return '0 s' if seconds <= 0 else 'ever'
    unit, scale = next(((u, s) for u, s in (('s', 1), ('ms', 1e-3), ('us', 1e-6)) if seconds >= s), ('ns', 1e-9))
    value = seconds / scale
    step = 10.0 ** (math.floor(math.log10(value)) - 1)
    return f'{math.floor(value / step + 1e-9) * step:.4g} {unit}'


# ---- Part 2: finding the filter at a net ----


def filter_at(graph: Graph, node: str, given: Collection[str]) -> Filter | str:
    """The filter between the nets in `given`, whose voltages are known, and `node`; else why there is none to rely on."""
    resistors, capacitors = [], []
    for e in _around(graph, node, given):
        here = node in (e.a, e.b)
        if e.kind == 'PORT' or e.a == e.b:
            continue
        if e.kind == 'C':
            other = e.b if e.a == node else e.a
            if not here:
                return f'{e.ref} behind the resistors stays charged after the event'
            if graph.rails.get(other) != 'ground':
                return f'{e.ref} joins {node} to {other}, not to ground'
            capacitors.append(e)
        elif e.kind == 'SW':
            return f'{e.ref} may switch during the event'
        elif e.kind == 'R' and graph.device(e.ref)[1].props.get('henries'):
            return f'{e.ref} is an inductor'
        elif here and e.kind != 'R':
            return f'{e.ref} feeds {node} past its resistors'
        elif here:
            resistors.append(e)
    if not capacitors or not resistors:
        return f'no {"resistor feeds" if capacitors else "capacitor to ground is at"} {node}'
    ohms, farads = [_low(graph, e, 'ohms') for e in resistors], [_low(graph, e, 'farads') for e in capacitors]
    for e, value in zip((*resistors, *capacitors), (*ohms, *farads)):
        if not value:
            return f'{e.ref} has no fixed value above 0'
    refs = [tuple(sorted({e.ref for e in some})) for some in (resistors, capacitors)]
    return Filter(1 / sum(1 / r for r in ohms), sum(farads), *refs)


def _around(graph, node, given):
    """The elements on the nets that hang together with a net, not past a net whose voltage is given."""
    seen, queue, found = {node}, [node], {}
    while queue:
        at = queue.pop()
        for i, e in enumerate(graph.elements):
            if at in (e.a, e.b) and i not in found:
                found[i] = e
                ends = {e.a, e.b} - {None} - seen - set(given) if e.kind != 'C' else set()
                seen |= ends
                queue += ends
    return list(found.values())


def _low(graph: Graph, element: Element, name: str) -> float | None:
    """The smallest a part's value can be; None when it is not known or moves with a condition such as temperature."""
    value, props = element.value.get(name), graph.device(element.ref)[1].props
    if value is None or name in element.value.get('behaviours', {}):
        return None
    return value * (1 - (props.get('tol') or 0)) * (1 - (props.get('derating') or 0))
