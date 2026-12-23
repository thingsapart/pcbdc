# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Testing a board's circuit declarations: mutations, and flips, the assertion they are used with.

A mutation is a callable that gives a changed copy of a netlist: its wiring, what is fitted, or the device set it
carries. Mutations act on the evaluation input, not on board sources, so they serve source boards and compiled
designs alike. flips() says what one mutation must do to the rows: a declaration is tested by a mistake it catches.

    from pcbdc.circuit.testing import flips, swap_pads

    class Mutations(unittest.TestCase):
        def test_exchanged_drain_and_source_fail(self):
            flips(self, build, swap_pads('Q1', '2', '3'), 'circuit:open-drain-pulldown:Q1',
                  to='fail', says=('drain and source are exchanged', 'body diode'))

Further mutations live with what they change: system.py (reverse_map, move_joint, reorient, on), clearance.py
(move, to_side, package), options.py (substitute).

Parts
  1. flips: what one mutation does to the rows
  2. Mutations of a netlist: swap_pads, rewire, set_value, remove, fit, refit, model, strip_evidence, option
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
import json
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    import unittest

    from pcbdc.board import NetRef, PinRef
    from pcbdc.circuit.devices import Device
    from pcbdc.circuit.graph import Netlist

Mutation: TypeAlias = 'Callable[[Netlist], Netlist]'  # gives a changed copy of a netlist


# ---- Part 1: flips ----


def flips(
    case: unittest.TestCase,
    build: Callable[[], Any],
    mutation: Callable[[Any], Any],
    id: str,
    *,
    to: str,
    says: Iterable[str] = (),
    also: Iterable[str] = (),
    variant: str | None = None,
) -> list[int]:
    """Assert what one mutation does to the rows of a subject. The row `id` passes before; after, it has the
    status `to` and every word of `says` in its reason, and exactly the rows in `also` change status or reason
    besides it. build() gives the subject: a Board or a compiled design, evaluated on its netlist (in `variant`,
    else in its first population variant), or anything with findings() that the mutation takes whole (a
    system). Returns the positions of the row's checks whose status changed."""
    from pcbdc.circuit import evaluate, netlists

    subject = build()
    if isinstance(subject, dict) or hasattr(subject, 'circuit'):
        intent = json.loads(subject['intent_json']) if isinstance(subject, dict) else subject.intent
        netlist = netlists(subject, variant=variant)[0]
        before, after = ({row['id']: row for row in evaluate(n, intent)} for n in (netlist, mutation(netlist)))
    else:
        before, after = ({row['id']: row for row in s.findings()} for s in (subject, mutation(subject)))
    case.assertEqual(before[id]['status'], 'pass', before[id]['reason'])
    case.assertEqual(after[id]['status'], to, after[id]['reason'])
    for word in says:
        case.assertIn(word, after[id]['reason'])
    said = lambda rows, key: (rows[key]['status'], rows[key]['reason']) if key in rows else None
    case.assertEqual(
        sorted(key for key in before.keys() | after.keys() if key != id and said(before, key) != said(after, key)),
        sorted(also),
    )
    return [
        i
        for i, (x, y) in enumerate(zip(before[id]['evidence']['checks'], after[id]['evidence']['checks']))
        if x['status'] != y['status']
    ]


# ---- Part 2: mutations of a netlist ----


def _mutation(change):
    """A mutation from a function that changes a netlist in place: it is applied to a copy."""

    def mutate(netlist):
        changed = netlist.copy()
        change(changed)
        return changed

    return mutate


def swap_pads(ref: str, a: str, b: str) -> Mutation:
    """Exchange the nets of two pads of a part."""

    def change(netlist):
        pads = netlist.parts[ref]['pads']
        pads[str(a)], pads[str(b)] = pads[str(b)], pads[str(a)]

    return _mutation(change)


def set_value(ref: str, value: str) -> Mutation:
    return _mutation(lambda netlist: netlist.parts[ref].update(value=value))


def remove(ref: str) -> Mutation:
    """Leave the part unfitted; its pads stay as lands on their nets."""
    return _mutation(lambda netlist: netlist.parts[ref].update(populated=False))


def rewire(pin: PinRef, net: NetRef | None) -> Mutation:
    """Put the pad 'REF.PAD' on another net; None leaves it unbound."""
    ref, _, pad = pin.rpartition('.')
    return _mutation(lambda netlist: netlist.parts[ref]['pads'].update({pad: getattr(net, 'name', net)}))


def refit(ref: str, **identity: str) -> Mutation:
    """Fit another exact part: mpn=, lcsc=, manufacturer=. Without any, no fitted part is declared."""
    return _mutation(lambda netlist: netlist.parts[ref].update(fitted=dict(identity) or None))


def fit(ref: str) -> Mutation:
    """Fit a part that the variant leaves unpopulated (or that was DNP)."""
    return _mutation(lambda netlist: netlist.parts[ref].update(populated=True))


def model(ref: str, device: Device | None = None) -> Mutation:
    """Give the part another device model; None takes it away: nothing is known through the part any more."""
    return _mutation(
        lambda netlist: netlist.devices.pop(ref) if device is None else netlist.devices.update({ref: device})
    )


def strip_evidence(ref: str, *claims: str) -> Mutation:
    """Take the named claims (pads, electrical, mechanical) out of what the evidence of the part's device has
    checked, for every part it covers; without names, drop the evidence."""

    def strip(evidence):
        return replace(
            evidence,
            checked=[c for c in evidence.checked if c not in claims],
            open={c: items for c, items in evidence.open.items() if c not in claims},
            siblings=[strip(s) for s in evidence.siblings],
        )

    def change(netlist):
        device = netlist.devices[ref]
        netlist.devices[ref] = replace(device, evidence=strip(device.evidence) if claims and device.evidence else None)

    return _mutation(change)


def option(name: str, **changes: Any) -> Mutation:
    """Change a build option as the netlist carries it: closed=, open=, fit=, unfit= (references), attach= ({land
    or pair: part}; {}: nothing attached), forbidden=. A wrong or incomplete configuration, without editing the board."""
    from pcbdc.circuit.options import declaration

    def change(netlist):
        item = netlist.options[name]
        fresh = declaration(name, **{key: value for key, value in changes.items() if key != 'forbidden'})
        item.update(
            {key: fresh[key] for key in changes if key != 'forbidden'},
            **({'forbidden': changes['forbidden']} if 'forbidden' in changes else {}),
        )

    return _mutation(change)
