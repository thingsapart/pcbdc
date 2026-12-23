# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""From simulation results to layout: how far each expectation is from its limit (slack), how much each piece of
copper moves it (sensitivity), what that allows before layout (budgets) and what is to blame after it
(attribution), each turned into a proposal the author can paste. Also the check of declared power loads against
simulated currents, and the `pcbdc sim` command line.

    pcbdc sim BOARD --budgets                    # before layout: budgets, criticality, proposals (budgets())
    pcbdc sim BOARD --layout out/b/seed-1        # after layout: rows, and for a failing one its copper (attribute())
    slack_of('impedance', dict(at_hz=1e7, max_ohm=0.25), measured)    # Slack(margin=0.11, fraction=0.44, ...)
    sensitivities(evaluate, elements)            # d slack / d element, one rerun per element
    bisect(evaluate, {}, element, ids)           # the value at which the tightest expectation just fails

The rule behind all of it: a simulator never sits in the placement or routing loop. A result becomes a limit on a
layout quantity the engine already understands (a distance between two pins, a track width, a placement pull), and
only declared expectations count. Only scalar measurements with a limit are interpreted; waveforms stay evidence.
Everything here is a proposal for the author, except one thing: in a run with the recipe option sim_feedback, the
attribution of a Hard layout row that rests on reviewed models and on extracted copper becomes a stronger
placement pull (lowering.sim_boosts), and the better of the passes is kept.

Bounds (BOUNDS): a first pass reruns each unknown once (at most 64 per analysis, or 64 branches per layout row), at
the worst corner and without the numerics check; the few that matter most are refined (bisection: at most 12
doublings and 10 halvings each; attribution: three reruns each for R, L and C). Every rerun goes through the result
cache of spice.py, keyed by deck text.

Parts
  1. Measuring and slack: measure, Slack, slack_of, slack_record
  2. Sensitivity and bisection: Element, sensitivities, bisect
  3. Running the variations: Runner, the netlist and layout evaluators
  4. Before layout: budgets, criticality, their translation into annotations
  5. After layout: attribution of a row to branches of copper, and the action for each
  6. Proposals and the words for them
  7. Declared power loads against simulated currents
  8. The command line: pcbdc sim
"""

from __future__ import annotations

import argparse
import cmath
import json
import math
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from pcbdc.circuit.graph import si
from pcbdc.project import cache_root

if TYPE_CHECKING:
    from pcbdc.board import Board, Report
    from pcbdc.circuit.graph import Graph

BOUNDS = dict(
    first_pass=64,  # unknowns (or branches) rerun once each, per analysis (per row)
    refine=4,  # unknowns given a budget by bisection
    doublings=12,  # bisection: steps to find a value that fails
    halvings=10,  # bisection: steps between the last value that holds and the first that fails
    refine_branches=3,  # branches whose R, L and C are varied separately
)
STEPS = dict(L=1e-9, R=0.01, C=10e-12)  # one typical layout step of each unknown: 1 nH, 10 mohm, 10 pF
UNITS = dict(L='H', R='ohm', C='F')
SCALE_STEP = 0.1  # a branch of extracted copper is scaled by 1 + this for its sensitivity
LOW_SLACK = 0.1  # a passing row with less slack than this fraction of its limit is attributed too
LOAD_BAND = (0.5, 1.2)  # a simulated load current within this share of the declared one confirms it
RHO_25C = 1.7241e-8 * (1 + 0.00393 * 5)  # ohm m, copper at 25 C (extract.py's formula at the default temperature)

# ---- Part 1: measuring and slack ----


class Measure(NamedTuple):
    value: float | None  # what was measured: volts, seconds, dB, degrees, hertz or ohms; None when it does not exist
    ok: bool  # within the expectation
    slack: float  # how far from the limit it is, in the same unit (negative when outside)
    said: str  # the value in words


class Slack(NamedTuple):
    """How far an expectation is from its limit: margin in the expectation's unit (negative when it fails, -inf
    when the quantity does not exist, e.g. never reaches), and fraction, the margin as a share of the limit (of
    half the window for a two-sided one; None for a limit of 0)."""

    margin: float
    fraction: float | None
    limit: float
    unit: str
    value: float | None = None
    corner: str = ''


def slack_of(expect: str, params: Mapping[str, Any], measured: Measure, corner: str = '') -> Slack:
    """The Slack of one measurement of an expectation."""
    limit, scale, unit = limit_of(expect, params, measured.value)
    margin = measured.slack
    fraction = None if not scale else (margin / scale if math.isfinite(margin) else -math.inf)
    return Slack(margin, fraction, limit, unit, measured.value, corner)


def limit_of(expect: str, p: Mapping[str, Any], value: float | None = None) -> tuple[float, float | None, str]:
    """(the limit that binds, what a fraction of slack is taken of, the unit). A two-sided window binds at its
    nearer end and its fractions are of half its width; a one-sided limit's of the limit's size."""
    one_sided = dict(below=('volts', 'V'), above=('volts', 'V'), reaches=('within_s', 's'), settles=('by_s', 's'))
    if expect in one_sided:
        key, unit = one_sided[expect]
        return p[key], abs(p[key]) or None, unit
    if expect == 'impedance':
        return p['max_ohm'], abs(p['max_ohm']) or None, 'ohm'
    low_key, high_key, unit = dict(
        value=('between', None, 'V'), corner=('within_hz', None, 'Hz'), gain=('min_db', 'max_db', 'dB'),
        phase=('min_deg', 'max_deg', 'deg'),
    )[expect]  # fmt: skip
    low, high = p[low_key] if high_key is None else (p.get(low_key), p.get(high_key))
    if low is None or high is None:
        limit = high if low is None else low
        return limit, abs(limit) or None, unit
    nearer = low if value is None or value - low <= high - value else high
    return nearer, (high - low) / 2 or None, unit


def slack_record(expect: str, params: Mapping[str, Any], table: Sequence[Mapping[str, Any]]) -> Report | None:
    """The stored slack of a judged row: its worst corner (as spice.judge tabulates them) as {margin, fraction,
    limit, unit, value, corner}; margin and fraction None when the quantity was not found at that corner."""
    if not table:
        return None
    worst = min(table, key=lambda r: -math.inf if r.get('slack') is None else r['slack'])
    margin = -math.inf if worst.get('slack') is None else worst['slack']
    found = slack_of(expect, params, Measure(worst.get('value'), margin >= 0, margin, ''), worst['corner'])
    finite = math.isfinite(found.margin)
    return dict(found._asdict(), margin=found.margin if finite else None, fraction=found.fraction if finite else None)


def measure(expect: str, p: Mapping[str, Any], scale: Sequence[float], values: Sequence[Any]) -> Measure:
    """One expectation on one waveform (scale: seconds, values: volts) or one sweep (scale: hertz, values: complex
    volts as [re, im] or complex)."""
    return _MEASURES[expect](p, list(scale), list(values))


def _below(p, t, v):
    peak = max(_window(t, v, p['after_s']))
    return Measure(peak, peak <= p['volts'], p['volts'] - peak, f'at most {si(peak, "V")}')


def _above(p, t, v):
    low = min(_window(t, v, p['after_s']))
    return Measure(low, low >= p['volts'], low - p['volts'], f'at least {si(low, "V")}')


def _reaches(p, t, v):
    start = _interpolate(t, v, p['after_s'])
    rising = start < p['volts']
    for k in range(1, len(t)):
        if t[k] < p['after_s']:
            continue
        if (v[k] >= p['volts']) if rising else (v[k] <= p['volts']):
            t0, v0 = (t[k - 1], v[k - 1]) if t[k - 1] >= p['after_s'] else (p['after_s'], start)
            at = t0 if v[k] == v0 else t0 + (p['volts'] - v0) * (t[k] - t0) / (v[k] - v0)
            took = max(at - p['after_s'], 0.0)
            return Measure(took, took <= p['within_s'], p['within_s'] - took, f'after {si(took, "s")}')
    return Measure(None, False, -math.inf, f'never {"rises to" if rising else "falls to"} {si(p["volts"], "V")}')


def _settles(p, t, v):
    low, high = p['band']
    outside = [k for k in range(len(t)) if not low <= v[k] <= high]
    if outside and outside[-1] == len(t) - 1:
        return Measure(None, False, -math.inf, f'ends at {si(v[-1], "V")}, outside the band')
    last = 0.0
    if outside:
        k = outside[-1]
        edge = high if v[k] > high else low
        last = t[k] + (edge - v[k]) * (t[k + 1] - t[k]) / (v[k + 1] - v[k]) if v[k + 1] != v[k] else t[k + 1]
    return Measure(last, last <= p['by_s'], p['by_s'] - last, f'inside from {si(last, "s")}')


def _value(p, t, v):
    found, (low, high) = _interpolate(t, v, p['at_s']), p['between']
    return Measure(found, low <= found <= high, min(found - low, high - found), si(found, 'V'))


def _gain(p, f, v):
    db = [20 * math.log10(max(abs(_complex(x)), 1e-30)) for x in v]
    values = _over(f, db, p, log=True)
    return _limits(values, p.get('min_db'), p.get('max_db'), 'dB')


def _phase(p, f, v):
    x = _interpolate_complex(f, [_complex(x) for x in v], p['at_hz'])
    degrees = math.degrees(cmath.phase(x))
    return _limits([degrees], p.get('min_deg'), p.get('max_deg'), 'deg')


def _impedance(p, f, v):
    ohms = _over(f, [abs(_complex(x)) for x in v], p, log=True)
    return _limits(ohms, None, p['max_ohm'], 'ohm')


def _corner(p, f, v):
    db = [20 * math.log10(max(abs(_complex(x)), 1e-30)) for x in v]
    low, high = p['within_hz']
    for k in range(1, len(f)):
        if abs(db[k] - db[0]) >= p['drop_db']:
            a, b = abs(db[k - 1] - db[0]), abs(db[k] - db[0])
            share = (p['drop_db'] - a) / (b - a) if b != a else 1.0
            hz = 10 ** (math.log10(f[k - 1]) + share * (math.log10(f[k]) - math.log10(f[k - 1])))
            return Measure(hz, low <= hz <= high, min(hz - low, high - hz), si(hz, 'Hz'))
    return Measure(None, False, -math.inf, f'the gain stays within {p["drop_db"]} dB of its start over the sweep')


def _limits(values, low, high, unit):
    least, most = min(values), max(values)
    slack = min(least - low if low is not None else math.inf, high - most if high is not None else math.inf)
    shown = f'{least:.4g} {unit}' if least == most else f'{least:.4g}..{most:.4g} {unit}'
    return Measure(most if high is not None else least, slack >= 0, slack, shown)


_MEASURES = dict(
    below=_below,
    above=_above,
    reaches=_reaches,
    settles=_settles,
    value=_value,
    gain=_gain,
    phase=_phase,
    corner=_corner,
    impedance=_impedance,
)


def _window(t, v, after):
    found = [v[k] for k in range(len(t)) if t[k] >= after]
    return found + ([_interpolate(t, v, after)] if after > 0 else [])


def _interpolate(t, v, at):
    if at <= t[0]:
        return v[0]
    for k in range(1, len(t)):
        if t[k] >= at:
            return v[k - 1] + (v[k] - v[k - 1]) * (at - t[k - 1]) / (t[k] - t[k - 1]) if t[k] != t[k - 1] else v[k]
    return v[-1]


def _interpolate_complex(f, v, at):
    logs = [math.log10(x) for x in f]
    re_ = _interpolate(logs, [x.real for x in v], math.log10(at))
    im_ = _interpolate(logs, [x.imag for x in v], math.log10(at))
    return complex(re_, im_)


def _over(f, values, p, log):
    """The values at at_hz (one) or in band (every point inside and both ends)."""
    logs = [math.log10(x) for x in f]
    if 'at_hz' in p:
        return [_interpolate(logs, values, math.log10(p['at_hz']))]
    low, high = (math.log10(x) for x in p['band'])
    inside = [values[k] for k in range(len(f)) if low <= logs[k] <= high]
    return inside + [_interpolate(logs, values, low), _interpolate(logs, values, high)]


def _complex(x):
    return complex(*x) if isinstance(x, (list, tuple)) else complex(x)


# ---- Part 2: sensitivity and bisection ----
#
# Both work on an evaluator: a function from a batch of variations ({element key: value}, the rest as evaluated)
# to the Slack of each expectation id in each. The spice evaluators of Part 3 run decks; the tests use a closed form.

Evaluate = Callable[[Sequence[Mapping[str, float]]], list[dict[str, Slack]]]


class Element(NamedTuple):
    """One quantity a layout decides: 'L U1.1' (the series inductance in pad U1.1's connection to its net), 'R U1.1',
    'C 3V3' (the capacitance of net 3V3 to the reference), or 'VDD~3' (branch 3 of the extracted copper of VDD,
    as a scale factor on it). nominal: its value as evaluated; step: the change a sensitivity is taken over."""

    key: str
    kind: str  # 'L', 'R', 'C' or 'branch'
    net: str
    nominal: float = 0.0
    step: float = 1.0

    @property
    def pad(self) -> str | None:
        """The pad of a pad unknown ('U1.1'), else None."""
        return self.key.split(' ', 1)[1] if self.kind in 'LR' and ' ' in self.key else None


class Sensitivity(NamedTuple):
    """What one step of an element does: per_unit {id: d margin / d element}, per_step {id: change of the slack
    fraction}, and harm, the largest loss of slack fraction over the ids (0 when the step only helps)."""

    element: Element
    per_unit: dict
    per_step: dict
    harm: float


class Budget(NamedTuple):
    """A budget found by bisection: value, the largest value tried at which every expectation holds; fails_at, the
    smallest at which one fails; status 'budget', 'fails-at-nominal', 'no-limit' (holds up to fails_at = the
    largest value tried) or 'skipped' (ngspice did not finish a variation: error says why); runs, the reruns it
    took."""

    value: float | None
    fails_at: float | None
    status: str
    runs: int
    error: str = ''


class Failed(dict):
    """What an evaluator gives for a variation ngspice did not finish: no slack at all, and the error. Sensitivities
    and bisection skip such a variation and say so; only the variation without parasitics is required."""

    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error


def sensitivities(
    evaluate: Evaluate,
    elements: Sequence[Element],
    base: Mapping[str, Slack] | None = None,
    skipped: list[Report] | None = None,
) -> tuple[dict[str, Slack], list[Sensitivity]]:
    """(the slack as evaluated, the sensitivity of every element, most harmful first): one rerun per element at
    nominal + step, all in one batch (base too when not given). The caller bounds the elements (BOUNDS). A variation
    ngspice did not finish is left out and added to `skipped` as {key, error}; without the base nothing is known
    (SimulationError)."""
    batch = ([] if base is not None else [{}]) + [{e.key: e.nominal + e.step} for e in elements]
    found = evaluate(batch)
    base = dict(base) if base is not None else found.pop(0)
    if isinstance(base, Failed):
        raise SimulationError(f'ngspice did not finish the variation without parasitics: {base.error}')
    out = []
    for element, slacks in zip(elements, found):
        if isinstance(slacks, Failed):
            if skipped is not None:
                skipped.append(dict(key=element.key, error=slacks.error))
            continue
        per_unit, per_step = {}, {}
        for id, before in base.items():
            after = slacks.get(id)
            if after is None or not (math.isfinite(before.margin) and math.isfinite(after.margin)):
                continue
            per_unit[id] = (after.margin - before.margin) / element.step
            if before.fraction is not None and after.fraction is not None:
                per_step[id] = after.fraction - before.fraction
        harm = max([-v for v in per_step.values()] + [0.0])
        out.append(Sensitivity(element, per_unit, per_step, harm))
    return base, sorted(out, key=lambda s: -s.harm)


def bisect(
    evaluate: Evaluate,
    values: Mapping[str, float],
    element: Element,
    ids: Iterable[str],
    guess: float | None = None,
) -> Budget:
    """The value of `element`, the others at `values`, at which the tightest of the expectations `ids` just fails:
    from its nominal value up, doubling the distance from nominal (from `guess`, else one step) until one fails,
    then halving the interval. Assumes the slack falls as the element grows (sensitivities says where it does)."""
    ids, runs = list(ids), 0

    def tightest(x):
        nonlocal runs
        runs += 1
        slacks = evaluate([{**values, element.key: x}])[0]
        if isinstance(slacks, Failed):
            raise _Unfinished(slacks.error)
        return min((slacks[i].margin for i in ids if i in slacks), default=-math.inf)

    try:
        return _bisect(tightest, element, guess, lambda: runs)
    except _Unfinished as error:
        return Budget(None, None, 'skipped', runs, f'ngspice did not finish a variation: {error}')


class _Unfinished(Exception):
    pass


def _bisect(tightest, element, guess, runs):
    low = element.nominal
    if tightest(low) < 0:
        return Budget(None, low, 'fails-at-nominal', runs())
    span = (guess - low) if guess is not None and guess > low else element.step
    high = low + span
    for _ in range(BOUNDS['doublings']):
        if tightest(high) < 0:
            break
        low, span = high, span * 2
        high = element.nominal + span
    else:
        return Budget(low, None, 'no-limit', runs())
    for _ in range(BOUNDS['halvings']):
        if high - low <= 0.01 * high:
            break
        middle = (low + high) / 2
        if tightest(middle) < 0:
            high = middle
        else:
            low = middle
    return Budget(low, high, 'budget', runs())


# ---- Part 3: running the variations ----


class SimulationError(RuntimeError):
    """ngspice did not finish a deck of a variation: nothing can be concluded from that batch."""


class Runner:
    """Runs decks for the evaluators through the result cache of spice.py; the decks a batch needs that the cache
    lacks run in one child process (the library) or one after another (the program). ran and reused count them."""

    def __init__(self, solver: Any) -> None:
        self.solver, self.ran, self.reused = solver, 0, 0

    def run(self, texts: Sequence[str], vectors: Sequence[Sequence[str]], tolerate: bool = False) -> list[Report]:
        """The results of the decks, cached or run. A deck ngspice did not finish raises SimulationError, or with
        tolerate stays in the list as its result ({ok: False, error})."""
        from pcbdc.sim import spice

        out = [spice.cached(self.solver, text) for text in texts]
        missing = [i for i, found in enumerate(out) if found is None]
        self.reused += len(texts) - len(missing)
        if missing and self.solver.way == 'program':
            fresh = [spice.simulate(self.solver, texts[i], vectors[i]) for i in missing]
        elif missing:
            done = spice._child(self.solver, [texts[i] for i in missing], spice.SETTINGS['limit_s'])
            fresh = done.get('results') or [dict(ok=False, error=done.get('error', 'no result'))] * len(missing)
        for i, result in zip(missing, fresh if missing else []):
            out[i] = spice.keep(self.solver, texts[i], result, vectors[i])
        self.ran += len(missing)
        failed = next((r for r in out if not r.get('ok')), None)
        if failed is not None and not tolerate:
            raise SimulationError(f'ngspice did not finish a variation: {failed.get("error")}')
        return out


def measured(plan: Any, items: Sequence[Report], result: Report, corner: str) -> dict[str, Slack]:
    """{id: Slack} of each expectation on one result: at every point the plan measures it, the worst."""
    out = {}
    for item in items:
        worst = None
        for label, node in plan.probes(item['params']['node']):
            values = result['vectors'].get(plan.names.node(node).lower())
            m = (
                Measure(None, False, -math.inf, 'not in the result')
                if values is None
                else measure(item['expect'], item['params'], result['scale'], values)
            )
            found = slack_of(item['expect'], item['params'], m, corner + (f' at {label}' if label else ''))
            worst = found if worst is None or found.margin < worst.margin else worst
        out[item['id']] = worst
    return out


class NetlistEvaluator:
    """The expectations of one analysis on the netlist with unknown pad parasitics (extract.ParasiticPlan), at one
    corner: a variation is {element key: value} of the unknowns."""

    def __init__(self, graph: Graph, items: Sequence[Report], runner: Runner, corner: str = 'nominal') -> None:
        self.graph, self.items, self.runner, self.corner = graph, list(items), runner, corner
        self.spec, self.nodes = items[0]['analysis'], [item['params']['node'] for item in items]

    def plan(self, values: Mapping[str, float] | None = None, currents: Iterable[str] = ()) -> Any:
        from pcbdc.sim.extract import ParasiticPlan

        return ParasiticPlan(self.graph, self.spec, self.nodes, values, currents)

    def __call__(self, batch: Sequence[Mapping[str, float]]) -> list[dict[str, Slack]]:
        """The slacks of each variation; Failed for one ngspice did not finish, so the others still count."""
        plans = [self.plan(values) for values in batch]
        return self._measure(plans, [self.corner] * len(plans), tolerate=True)

    def _measure(self, plans, corners, tolerate=False):
        chosen = [next(c for c in p.corners() if c.name == name) for p, name in zip(plans, corners)]
        results = self.runner.run([p.deck(c) for p, c in zip(plans, chosen)], [p.saved() for p in plans], tolerate)
        return [
            measured(p, self.items, r, c.name) if r.get('ok') else Failed(str(r.get('error')))
            for p, r, c in zip(plans, results, chosen)
        ]

    def every_corner(self) -> dict[str, Slack]:
        """{id: Slack} at the worst of every corner, without parasitics; the worst corner becomes self.corner."""
        plan = self.plan()
        corners = plan.corners()
        found = self._measure([plan] * len(corners), [c.name for c in corners])
        worst = {i: min((f[i] for f in found), key=lambda s: s.margin) for i in found[0]}
        tightest = min(worst.values(), key=lambda s: math.inf if s.fraction is None else s.fraction)
        self.corner = tightest.corner.split(' at ')[0]
        return worst


class LayoutEvaluator(NetlistEvaluator):
    """The expectations of one analysis on a saved board's copper at one corner: a variation scales branches,
    {'VDD~3': f} all of R, L and C of branch 3 of VDD, {'VDD~3 L': f} its inductance only (R, C likewise)."""

    def __init__(self, graph: Graph, items: Sequence[Report], runner: Runner, layout: Any, corner: str) -> None:
        super().__init__(graph, items, runner, corner)
        self.layout = layout

    def plan(self, values: Mapping[str, float] | None = None, currents: Iterable[str] = ()) -> Any:
        from pcbdc.sim.extract import ScaledLayoutPlan

        scale = {}
        for key, f in (values or {}).items():
            branch, _, only = key.partition(' ')
            r, l, c = scale.get(branch, (1.0, 1.0, 1.0))
            scale[branch] = (r * f if only in ('', 'R') else r, l * f if only in ('', 'L') else l,
                             c * f if only in ('', 'C') else c)  # fmt: skip
        return ScaledLayoutPlan(self.graph, self.spec, self.nodes, self.layout, scale)


def analyses_of(subject: Any, only: Iterable[str] | None = None) -> tuple[Graph, dict[str, list[Report]]]:
    """The graph of a Board or a compiled design (its first population variant) and its declared expectations by
    analysis (all, or those named in `only`)."""
    from pcbdc.circuit import Graph, netlists

    intent = json.loads(subject.get('intent_json') or '{}') if isinstance(subject, dict) else subject.intent
    graph = Graph(netlists(subject)[0])
    names, found = None if only is None else set(only), {}
    for item in intent.get('circuit_analyses', []):
        if names is None or item['analysis']['name'] in names:
            found.setdefault(item['analysis']['name'], []).append(item)
    return graph, found


def reviewed(plan: Any) -> tuple[bool, str]:
    """(whether a plan rests on reviewed models only, why not): no unverified claim and no ideal approximation."""
    claims = [c['reason'] for c in plan.claims if c.get('status') == 'unverified']
    ideal = [n for n in plan.notes if 'ideal approximation' in n]
    if claims or ideal:
        return False, '; '.join(claims + ideal)
    return True, ''


# ---- Part 4: before layout: budgets ----
#
# The steps for each analysis, as BUDGET_STEPS says: every corner without parasitics (the worst corner is where
# the rest happens), the unknowns of every pad and net the analysis reaches, one rerun each, a budget by bisection
# for the few that cost the most slack per step, then each budget in layout terms (Facts, translate).

BUDGET_STEPS = ('every corner', 'unknowns', 'first pass', 'bisection', 'translation', 'criticality')


class Facts:
    """What a translation into layout terms needs: the stackup materials, the planes {layer index: net}, each net's
    layers and width, the fabrication limits, the declared pin distances and which parts are capacitors. of_board
    has all of it; of_design (a run's compiled design) the materials, the distances and the capacitors."""

    def __init__(self, stack: Report, graph: Graph, *, planes=None, policies=None, track_width=0.2, via_drill=0.3,
                 proximity=()) -> None:  # fmt: skip
        self.stack, self.layers = stack, list(stack['layers'])
        self.planes, self.policies = dict(planes or {}), dict(policies or {})
        self.track_width, self.via_drill = track_width, via_drill
        self.proximity = {
            frozenset((item['a'], item['b'])): dict(item, maximum_mm=item['maximum_nm'] / 1e6) for item in proximity
        }
        self.capacitors = {ref for ref in graph.parts if (graph.device(ref)[1] or _NoDevice).kind == 'capacitor'}

    @classmethod
    def of_board(cls, board: Board, graph: Graph) -> Facts:
        from pcbdc.transmission import stack_of

        stack = stack_of(board.stackup.to_dict())
        return cls(stack, graph, planes={stack['layers'].index(p['layer']): p['net'] for p in board.physical['planes']},
                   policies=board.routing.get('net_policies', {}), track_width=board.fabrication.track_width,
                   via_drill=board.fabrication.via_drill, proximity=board.intent.get('pin_proximity', []))  # fmt: skip

    @classmethod
    def of_design(cls, design: Report, graph: Graph) -> Facts:
        intent = json.loads(design.get('intent_json') or '{}')
        return cls(intent['cross_section'], graph, proximity=intent.get('pin_proximity', []))

    def route(self, net: str) -> tuple[int, float]:
        """(layer index, width mm) a net is routed at: its first allowed outer layer (else its first), its width."""
        policy = self.policies.get(net, {})
        allowed = [self.layers.index(name) for name in policy.get('layers', self.layers) if name in self.layers]
        outer = [i for i in allowed if i in (0, len(self.layers) - 1)]
        return (outer or allowed or [0])[0], policy.get('width_mm', self.track_width)

    def line(self, net: str) -> tuple[Any, str]:
        """(the Line of the net's track over its nearest plane, words for where) or (None, what is missing)."""
        from pcbdc.transmission import line_on

        layer, width = self.route(net)
        above = max((p for p in self.planes if p < layer), default=None)
        below = min((p for p in self.planes if p > layer), default=None)
        if above is None and below is None:
            return None, 'the board declares no plane: board.plane(net, layer=...) gives the line its reference'
        if layer in (0, len(self.layers) - 1):
            above, below = (None, below) if layer == 0 else (above, None)
        line = line_on(self.stack, layer, above, below, width)
        if not line.valid:
            return None, line.reason
        plane = self.layers[below if below is not None else above]
        return line, f'at {width:g} mm on {self.layers[layer]} over {plane}'

    def declared(self, a: str, b: str) -> Report | None:
        return self.proximity.get(frozenset((a, b)))


class _NoDevice:
    kind = None


def budgets(board: Board, only: Iterable[str] | None = None, runner: Runner | None = None) -> Report:
    """The budgets of a board's analyses before layout (see the banner above): per analysis its expectations with
    their slack, the unknowns ranked by sensitivity, the budgets with their translation, then the criticality of
    every net and the proposals. Nothing is added to the board."""
    from pcbdc.sim import spice

    graph, analyses = analyses_of(board, only)
    solver = spice.find()
    report = dict(board=board.name, bounds=BOUNDS, steps=STEPS, analyses=[], criticality=[], proposals=[])
    if solver is None:
        report['unavailable'] = spice.not_found()
        return report
    runner = runner or Runner(solver)
    facts = Facts.of_board(board, graph)
    for name, items in analyses.items():
        report['analyses'].append(_analysis_budgets(name, items, graph, facts, runner))
    report['criticality'] = criticality(report['analyses'])
    report['proposals'] = tightest(
        [b['proposal'] for a in report['analyses'] for b in a['budgets'] if b.get('proposal')]
    )
    report['runs'] = dict(ran=runner.ran, reused=runner.reused)
    return report


def _analysis_budgets(name, items, graph, facts, runner):
    """One analysis through BUDGET_STEPS."""
    evaluate = NetlistEvaluator(graph, items, runner)
    plan = evaluate.plan()
    ok, why = reviewed(plan)
    out = dict(analysis=name, kind=items[0]['analysis']['kind'], at=items[0]['analysis'].get('at'), reviewed=ok,
               not_reviewed=why, expectations=[], budgets=[], sensitivities=[], left_out=[], skipped=[])  # fmt: skip
    if plan.gaps:
        return dict(out, unverified='; '.join(g['reason'] for g in plan.gaps))
    try:
        worst = evaluate.every_corner()
        out['corner'] = evaluate.corner
        out['expectations'] = [dict(id=item['id'], words=expectation_words(item), cls=item.get('cls', 'hard'),
                                    **worst[item['id']]._asdict()) for item in items]  # fmt: skip
        elements = unknowns(plan)
        out['left_out'] = [e.key for e in elements[BOUNDS['first_pass'] :]]
        base, found = sensitivities(evaluate, elements[: BOUNDS['first_pass']], skipped=out['skipped'])
        out['sensitivities'] = [
            dict(key=s.element.key, kind=s.element.kind, net=s.element.net, harm=s.harm, per_unit=s.per_unit)
            for s in found
        ]
        chosen = [s for s in found if s.harm > 0][: BOUNDS['refine']]
        pin = _supply_pin(items, plan)
        chosen += [s for s in found if s.harm > 0 and s.element.key == f'L {pin}' and s not in chosen]
        for s in chosen:
            out['budgets'].append(_budget(s, base, items, evaluate, facts, found, plan, ok))
        distances = {b['pad']: b['proposal']['maximum_mm'] for b in out['budgets']
                     if b['kind'] == 'L' and (b.get('proposal') or {}).get('kind') == 'distance'}  # fmt: skip
        for b in out['budgets']:
            if b['kind'] == 'R' and b['status'] == 'budget' and b['pad'] in distances:
                b.update(translate(dict(b, distance_mm=distances[b['pad']]), facts, plan, b.get('partner')))
        out['decoupling'] = decoupling(pin, out['budgets'], facts)
    except SimulationError as error:
        out['unverified'] = str(error)
    return out


def _supply_pin(items, plan):
    """The pad an impedance analysis injects at ('U1.42'), or None: the pin whose decoupling is asked about."""
    a = items[0]['analysis']
    if a['kind'] != 'ac' or not a.get('inject') or not any(i['expect'] == 'impedance' for i in items):
        return None
    return plan.sources_at.get(a['inject'])


def decoupling(pin: str | None, rows: Sequence[Mapping[str, Any]], facts: Facts) -> Report | None:
    """What a supply-pin analysis says about the distance to its capacitors: the inductance budget of the pin's own
    connection to its net (on the netlist the capacitors all sit on that net, so it is the copper every one of them
    is reached through), in mm, against each distance the board declares from that pin."""
    if pin is None:
        return None
    row = next((r for r in rows if r['key'] == f'L {pin}'), None)
    if row is None:
        return dict(pin=pin, status='no-budget', words=f'{pin}: its connection costs no slack the first pass found')
    declared = sorted(
        (dict(id=d['id'], other=next(p for p in pair if p != pin), maximum_mm=d['maximum_mm']) for pair, d in
         facts.proximity.items() if pin in pair),
        key=lambda d: (d['maximum_mm'], d['other']),
    )  # fmt: skip
    found = dict(pin=pin, status=row['status'], henries=row.get('value'), declared=declared,
                 maximum_mm=(row.get('proposal') or {}).get('maximum_mm'), layout=row.get('layout'),
                 missing=row.get('missing'), reviewed=row['reviewed'])  # fmt: skip
    for d in declared:
        if found['maximum_mm'] is not None:
            d['holds'] = d['maximum_mm'] <= found['maximum_mm']
    return found


def unknowns(plan: Any) -> list[Element]:
    """The unknowns of a ParasiticPlan as Elements, inductances first, then capacitances, then resistances (the
    order the first pass keeps when it has to leave some out); within a kind the pads of the source and of the nets
    asked about first, the reference net's last."""
    order = dict(L=0, C=1, R=2)
    asked = set(plan.sources_at.values())
    found = [Element(key, kind, net, 0.0, STEPS[kind]) for key, kind, net in plan.unknowns()]
    reference = plan.reference()
    return sorted(found, key=lambda e: (order[e.kind], e.pad not in asked, e.net == reference, e.key))


def _budget(s, base, items, evaluate, facts, found, plan, ok):
    """The budget row of one harmful unknown: bisection, then its translation."""
    ids = [i for i, v in s.per_step.items() if v < 0]
    tight = min(ids, key=lambda i: base[i].margin / -s.per_unit[i] if s.per_unit[i] < 0 else math.inf)
    guess = base[tight].margin / -s.per_unit[tight] if s.per_unit[tight] < 0 else None
    budget = bisect(evaluate, {}, s.element, ids, guess)
    item = next(i for i in items if i['id'] == tight)
    row = dict(key=s.element.key, kind=s.element.kind, net=s.element.net, pad=s.element.pad, status=budget.status,
               value=budget.value, fails_at=budget.fails_at, unit=UNITS[s.element.kind], runs=budget.runs, id=tight,
               expectation=expectation_words(item), harm=s.harm, reviewed=ok)  # fmt: skip
    if budget.status != 'budget':
        return row
    partner = partner_of(s.element, facts, found, plan)
    row['partner'] = partner
    row.update(translate(row, facts, plan, partner))
    reference = plan.reference()
    row['words'] = (
        f'{row["expectation"]} ({tight}) holds while {element_words(s.element, partner, reference)} '
        f'stays below {si(budget.value, UNITS[s.element.kind])}' + ('' if ok else ' (rests on models not reviewed)')
    )
    return row


def partner_of(element: Element, facts: Facts, found: Sequence[Sensitivity], plan: Any) -> str | None:
    """The pin at the other end of the copper a pad's unknown stands for. A capacitor's pad: the pin the analysis
    is measured or driven at on that net, else the not-capacitor pad on the net whose inductance costs the most,
    else the pin a declared distance pairs it with. Any other pad: the pin a declared distance pairs it with, else
    the capacitor pad on the net whose inductance costs the most, else the source pin of the net."""
    pad = element.pad
    if pad is None:
        return None
    is_cap = pad.rpartition('.')[0] in facts.capacitors
    source = plan.sources_at.get(element.net)
    declared = next((next(p for p in pair if p != pad) for pair in facts.proximity if pad in pair), None)
    costly = next(
        (s.element.pad for s in found
         if s.element.kind == 'L' and s.element.net == element.net and s.element.pad not in (None, pad) and s.harm > 0
         and (s.element.pad.rpartition('.')[0] in facts.capacitors) != is_cap),
        None,
    )  # fmt: skip
    order = [source if source != pad else None, costly, declared] if is_cap else [declared, costly, source]
    return next((p for p in order if p and p != pad), None)


def translate(row: Mapping[str, Any], facts: Facts, plan: Any, partner: str | None) -> Report:
    """A budget in layout terms: {layout, proposal} or {missing}. An inductance or resistance between two pins
    becomes a distance (decouple or pin_proximity) or a width (route_net); on the reference net, a via to its plane;
    a capacitance of a net, a routed length."""
    kind, net, value, pad = row['kind'], row['net'], row['value'], row['pad']
    reason = f'from sim budget {row["id"]}'
    reference = plan.reference()
    if kind == 'L' and net == reference:
        return _via_budget(row, facts)
    line, where = facts.line(net)
    if line is None:
        return dict(missing=where)
    layer, width = facts.route(net)
    if kind == 'C':
        mm = value / (line.farads_per_m * 1e-3)
        return dict(layout=f'{net} routed at most {mm:.1f} mm long {where} ({line.farads_per_m * 1e9:.3g} pF/mm)',
                    proposal=dict(kind='length', net=net, maximum_mm=round(mm, 1), annotation=None,
                                  words=f'keep the copper of {net} under {mm:.1f} mm {where}: no annotation limits a '
                                  "net's routed length, so place the parts it joins within that",
                                  reason=reason))  # fmt: skip
    if kind == 'L':
        mm = math.floor(value / (line.henries_per_m * 1e-3) * 10) / 10
        return dict(layout=f'within {mm:.1f} mm of {partner or "its partner"} {where} '
                    f'({line.henries_per_m * 1e6:.3g} nH/mm)',
                    proposal=distance_proposal(pad, partner, mm, facts, reason))  # fmt: skip
    pair = facts.declared(pad, partner) if partner else None
    length = row.get('distance_mm') or (pair['maximum_mm'] if pair else None)
    thickness = facts.stack['copper_mm'][layer] * 1e-3
    if length is None:
        per = RHO_25C * 10e-3 / (thickness * value) * 1e3
        return dict(layout=f'at least {per:.2f} mm wide for each 10 mm of track on {facts.layers[layer]}')
    needed = RHO_25C * length * 1e-3 / (thickness * value) * 1e3
    annotation = f"board.route_net(n['{net}'], width_mm={math.ceil(needed * 100) / 100:g})" if needed > width else None
    return dict(layout=f'at least {needed:.2f} mm wide over {length:g} mm on {facts.layers[layer]}',
                proposal=dict(kind='width', net=net, width_mm=round(needed, 2), annotation=annotation, reason=reason,
                              words=f'{net} needs {needed:.2f} mm' + ('' if annotation else
                                                                       f', the declared {width:g} mm holds it')))  # fmt: skip


def _via_budget(row, facts):
    """An inductance budget on the reference net: the pad's way down to the plane of that net."""
    from pcbdc.sim.extract import layer_heights, via_inductance

    planes = [i for i, net in facts.planes.items() if net == row['net']]
    if not planes:
        return dict(missing=f'{row["net"]} has no plane: board.plane({row["net"]!r}, layer=...) gives its pads one')
    heights = layer_heights(facts.stack)
    one = via_inductance(abs(heights[planes[0]] - heights[0]), facts.via_drill * 1e-3 / 2)
    count = max(1, math.ceil(one / row['value'])) if row['value'] > 0 else None
    words = (f'{row["pad"]} to the {row["net"]} plane on {facts.layers[planes[0]]}: a via at the pad '
             f'(one is about {one * 1e9:.2f} nH)' + (f', {count} in parallel' if count and count > 1 else ''))  # fmt: skip
    return dict(layout=words, proposal=dict(kind='via', pad=row['pad'], net=row['net'], vias=count, annotation=None,
                                            words=words, reason=f'from sim budget {row["id"]}'))  # fmt: skip


def distance_proposal(pad: str, partner: str | None, mm: float, facts: Facts, reason: str) -> Report:
    """The annotation that keeps two pins within mm: decouple between a pin and a capacitor, pin_proximity between
    any other two; against a distance the board already declares for them, the change or that it already holds."""
    if partner is None:
        return dict(kind='distance', pins=[pad], maximum_mm=mm, annotation=None, reason=reason,
                    words=f'{pad}: no partner pin found for the budget; keep its connection under {mm:.1f} mm')  # fmt: skip
    declared = facts.declared(pad, partner) if facts else None
    caps = [p for p in (pad, partner) if facts and p.rpartition('.')[0] in facts.capacitors]
    if len(caps) == 1:
        pin = partner if caps[0] == pad else pad
        annotation = (f"board.decouple('{pin}', '{caps[0].rpartition('.')[0]}', maximum_mm={mm:g}, "
                      f"reason='{reason}')")  # fmt: skip
    else:
        annotation = (f"board.pin_proximity('sim-budget:{pad}-{partner}', '{pad}', '{partner}', maximum_mm={mm:g}, "
                      f"reason='{reason}')")  # fmt: skip
    words = f'{pad} within {mm:g} mm of {partner}'
    if declared is not None and declared['maximum_mm'] <= mm:
        return dict(kind='distance', pins=[pad, partner], maximum_mm=mm, annotation=None, reason=reason,
                    words=f'{words}: the declared {declared["id"]} ({declared["maximum_mm"]:g} mm) already holds it')  # fmt: skip
    if declared is not None:
        words += f': tighten the declared {declared["id"]} from {declared["maximum_mm"]:g} mm'
    return dict(kind='distance', pins=[pad, partner], maximum_mm=mm, annotation=annotation, reason=reason, words=words,
                declared=declared and declared['id'])  # fmt: skip


def tightest(proposals: Iterable[Report]) -> list[Report]:
    """The proposals with one per connection: of two distances between the same two pins (both pads of one track
    give a budget) the shorter, of two widths for one net the wider."""
    kept: dict[tuple, Report] = {}
    for p in proposals:
        key = (p['kind'], frozenset(p.get('pins') or [p.get('pad') or p.get('net')]))
        old = kept.get(key)
        smaller = p.get('maximum_mm', 0) < old.get('maximum_mm', 0) if old else True
        wider = p.get('width_mm', 0) > old.get('width_mm', 0) if old else True
        if old is None or (smaller if 'maximum_mm' in p else wider):
            kept[key] = p
    return list(kept.values())


def criticality(analyses: Sequence[Mapping[str, Any]]) -> list[Report]:
    """Per net, how many typical layout steps (STEPS) on its worst connection its tightest expectation can take
    before it fails: the slack fraction of each expectation the net influences divided by the loss of fraction one
    step there causes, the smallest over them. Smallest first: the nets to lay out first."""
    best: dict[str, Report] = {}
    for a in analyses:
        fractions = {e['id']: e['fraction'] for e in a.get('expectations', [])}
        for s in a.get('sensitivities', []):
            for id, per_unit in s['per_unit'].items():
                loss = -per_unit * STEPS[s['kind']] / _scale_of(a, id)
                if loss <= 0 or fractions.get(id) is None:
                    continue
                steps = max(fractions[id], 0.0) / loss
                if s['net'] not in best or steps < best[s['net']]['steps']:
                    best[s['net']] = dict(net=s['net'], steps=steps, id=id, element=s['key'])
    return sorted(best.values(), key=lambda r: r['steps'])


def _scale_of(analysis, id):
    e = next(e for e in analysis['expectations'] if e['id'] == id)
    return abs(e['margin'] / e['fraction']) if e['fraction'] else 1.0


# ---- Part 5: after layout: attribution ----
#
# A layout row that fails, or passes with little slack, is traced to its copper: every extracted branch of the nets
# in the analysis is scaled by 1 + SCALE_STEP once (one rerun each, at the row's worst corner), and its share of
# the shortfall is its first-order contribution, the change of margin over the step, against the sum of all that
# cost margin. The top few are varied in R, L and C separately to say which of them matters and so which action
# helps: bring the parts closer, widen the track, add a via in parallel, or move to a layer over a plane.


def attribute(
    graph: Graph, items: Sequence[Report], layout: Any, row: Mapping[str, Any], runner: Runner, facts: Any = None
) -> Report:
    """The attribution of one layout row (see the banner above): {id, margin, fraction, branches [...], runs}; each
    branch with its pads, what it is, its share, its dominant quantity, the action and the proposal."""
    from pcbdc.sim.extract import ScaledLayoutPlan

    base_id = row['id'].partition(':layout:')[0]
    item = next(i for i in items if i['id'] == base_id)
    slack = row['evidence'].get('slack') or {}
    corner = (slack.get('corner') or 'nominal').split(' at ')[0]
    evaluate = LayoutEvaluator(graph, [item], runner, layout, corner)
    plan = ScaledLayoutPlan(graph, item['analysis'], [item['params']['node']], layout, {})
    ok, why = reviewed(plan)
    if plan.gaps:
        return dict(id=row['id'], unverified='; '.join(g['reason'] for g in plan.gaps), branches=[], reviewed=ok)
    copper = {net: c for net, (c, *_) in plan.copper.items()}
    keys = sorted((f'{net}~{k}' for net, c in copper.items() for k in range(len(c.branches))),
                  key=lambda key: -_branch(copper, key).henries)  # fmt: skip
    out = dict(id=row['id'], expectation=expectation_words(item), reviewed=ok, not_reviewed=why, branches=[],
               left_out=keys[BOUNDS['first_pass'] :])  # fmt: skip
    elements = [Element(key, 'branch', key.partition('~')[0], 1.0, SCALE_STEP) for key in keys[: BOUNDS['first_pass']]]
    try:
        base, found = sensitivities(evaluate, elements)
        mine = base[item['id']]
        out.update(margin=mine.margin, fraction=mine.fraction, unit=mine.unit, corner=mine.corner)
        contributions = {s.element.key: -s.per_unit.get(item['id'], 0.0) for s in found}
        ranked = rank(contributions)
        ranked = ranked[:1] + [r for r in ranked[1:] if r['share'] >= 0.1]  # the few that account for the most
        for entry in ranked[: BOUNDS['refine_branches']]:
            entry['dominant'] = _dominant(evaluate, entry['key'], item['id'], mine)
        target = LOW_SLACK * abs(mine.limit) if mine.margin >= 0 else 0.0
        for entry in ranked[: BOUNDS['refine_branches']]:
            entry.update(
                describe_branch(copper, entry['key'], facts.capacitors if facts else (), layout.geometry['layers'])
            )
            entry.update(action(entry, mine, target, facts, item))
        out['branches'] = ranked[: BOUNDS['refine_branches']]
    except SimulationError as error:
        out['unverified'] = str(error)
    out['runs'] = dict(ran=runner.ran, reused=runner.reused)
    return out


def _branch(copper, key):
    net, _, k = key.partition('~')
    return copper[net].branches[int(k)]


def rank(contributions: Mapping[str, float]) -> list[Report]:
    """The branches that cost margin, largest share first: [{key, contribution, share}], shares of the sum of the
    positive contributions (a branch whose growth helps has none)."""
    harmful = {k: c for k, c in contributions.items() if c > 0}
    total = sum(harmful.values())
    return [dict(key=k, contribution=c, share=c / total) for k, c in sorted(harmful.items(), key=lambda kv: -kv[1])]


def _dominant(evaluate, key, id, base):
    """Which of R, L and C of a branch costs the most margin, by one rerun each."""
    found = evaluate([{f'{key} {q}': 1 + SCALE_STEP} for q in 'RLC'])
    loss = {q: base.margin - f[id].margin for q, f in zip('RLC', found) if not isinstance(f, Failed)}
    return max(loss, key=loss.get) if loss else None


_TRACK = re.compile(r'track (\S+) ([\d.]+) mm, ([\d.]+) mm wide')


def describe_branch(
    copper: Mapping[str, Any], key: str, capacitors: Iterable[str] = (), layers: Sequence[str] = ()
) -> Report:
    """What a branch is and where: {ends (the pads at or electrically nearest each end), pull (per end the pad a
    placement pull would act on: the pad there, else the nearest capacitor pad, else the nearest pad), henries,
    ohms, farads, length_mm, layers, widths, vias, estimate, no_line, to_plane, words} from the extracted branch."""
    net, _, k = key.partition('~')
    c = copper[net]
    b = c.branches[int(k)]
    reached = [_reach(c, b, end) for end in (b.a, b.b)]
    ends = [[p for cost, p in r if cost == r[0][0]] if r else [] for r in reached]
    planes = {node: f'the {net} plane on {_layer(layer, layers)}' for layer, node in c.zones.items()}
    capacitors = set(capacitors)
    pull = []
    for end, r in zip(ends, reached):
        caps = [p for _, p in r if p.rpartition('.')[0] in capacitors]
        pull.append(end[0] if end and r[0][0] == 0 else (caps or end or [None])[0])
    if capacitors and not any(p and p.rpartition('.')[0] in capacitors for p in pull):
        # Neither end is a capacitor: the capacitor nearest beyond one end is what can move to the other.
        beyond = [(c, i, p) for i, r in enumerate(reached) for c, p in r if p.rpartition('.')[0] in capacitors]
        if beyond:
            _, i, p = min(beyond)
            pull[i] = p
    named = []
    for end, found, r, toward in zip((b.a, b.b), ends, reached, pull):
        if end in planes:
            named.append(planes[end])
        elif r and r[0][0] == 0:
            named.append('/'.join(found))
        else:  # a junction: the pad nearest it, and the pad a pull would act on when that is another
            named.append(f'the junction by {"/".join(found) or "no pad"}' + (f' (toward {toward})' if toward and
                                                                               toward not in found else ''))  # fmt: skip
    named.sort(key=lambda words: words.startswith('the '))  # a pad first
    tracks = [m.groups() for m in (_TRACK.match(w) for w in b.what) if m]
    length = sum(float(t[1]) for t in tracks)
    layers = list(dict.fromkeys(t[0] for t in tracks))
    widths = list(dict.fromkeys(float(t[2]) for t in tracks))
    vias = len({s for s, w in zip(b.sources, b.what) if w.startswith('via')})
    return dict(net=net, ends=ends, pull=pull, henries=b.henries, ohms=b.ohms, farads=sum(b.farads.values()),
                length_mm=length, layers=layers, widths=widths, vias=vias, estimate=b.estimate,
                no_line=any('no line' in w for w in b.what), to_plane=bool({b.a, b.b} & set(c.zones.values())),
                words=branch_words(named, b.henries, length, layers, widths, vias))  # fmt: skip


def branch_words(ends, henries, length, layers, widths, vias) -> str:
    """'C12.1 to U5.3: 6.2 nH over 9.1 mm on F.Cu at 0.2 mm plus 2 vias'."""
    where = ' to '.join(e if isinstance(e, str) else '/'.join(e) or 'a junction' for e in ends)
    copper = f'over {length:.1f} mm on {", ".join(layers)} at {"/".join(f"{w:g}" for w in widths)} mm' if layers else ''
    via = f'{vias} via{"s" if vias != 1 else ""}' if vias else ''
    body = ' plus '.join(x for x in (copper, via) if x)
    return f'{where}: {henries * 1e9:.2f} nH' + (f' {body}' if copper else f' in {body}' if via else '')


def _layer(layer, names):
    return names[layer] if isinstance(layer, int) and layer < len(names) else str(layer)


def _reach(copper, branch, node):
    """[(inductance on the way, pad)] of the pads the rest of the copper reaches from a branch end, nearest first
    (a pad at the end itself costs 0)."""
    import heapq

    at = defaultdict(list)
    for pad, n in copper.pads.items():
        at[n].append(pad)
    best, queue, found = {node: 0.0}, [(0.0, node)], []
    while queue:
        cost, n = heapq.heappop(queue)
        if cost > best.get(n, math.inf):
            continue
        found += [(cost, p) for p in sorted(at.get(n, []))]
        for other in copper.branches:
            if other is branch or n not in (other.a, other.b):
                continue
            far = other.b if n == other.a else other.a
            if cost + other.henries < best.get(far, math.inf):
                best[far] = cost + other.henries
                heapq.heappush(queue, (cost + other.henries, far))
    return sorted(found)


def action(entry: Mapping[str, Any], mine: Slack, target: float, facts: Any, item: Mapping[str, Any]) -> Report:
    """The action that helps a branch, from what pcbdc can do, with its proposal: {action, proposal}. Needed: the
    margin to recover (to 0 for a failing row, to LOW_SLACK of the limit for a passing one) as a share of what the
    branch costs; the length or width that recovers it alone."""
    needed = max(target - mine.margin, 0.0)
    share_of_branch = needed / entry['contribution'] if entry['contribution'] > 0 else math.inf
    pads = [p for p in entry['pull'] if p]
    refs = [p.rpartition('.')[0] for p in pads]
    reason = f'from sim attribution {item["id"]}'
    net = entry['net']
    if entry['vias'] and (entry['length_mm'] < 1 or entry.get('to_plane')):
        return dict(action='add a via in parallel',
                    proposal=dict(kind='via', pads=pads, annotation=None, reason=reason,
                                  words=f'a second via beside the one at {pads[0] if pads else entry["net"]}'))  # fmt: skip
    if entry['no_line']:
        return dict(action='move to a layer over a plane',
                    proposal=dict(kind='layer', net=net, annotation=None, reason=reason,
                                  words=f"route {net} on a layer next to a plane (board.route_net(n['{net}'], "
                                  'layers=[...]))'))  # fmt: skip
    if entry.get('dominant') == 'R' and entry['widths']:
        width = entry['widths'][0] / max(1 - min(share_of_branch, 0.9), 0.1)
        annotation = f"board.route_net(n['{net}'], width_mm={math.ceil(width * 100) / 100:g})"
        return dict(action='widen the track',
                    proposal=dict(kind='width', net=net, width_mm=round(width, 2), reason=reason,
                                  annotation=annotation, words=f'{net} at least {width:.2f} mm wide'))  # fmt: skip
    if len(pads) == 2 and refs[0] != refs[1] and entry['length_mm']:
        mm = max(round(entry['length_mm'] * max(1 - share_of_branch, 0.0), 1), 0.5)
        proposal = distance_proposal(pads[0], pads[1], mm, facts, reason)
        alone = '' if share_of_branch <= 1 else ' (this branch alone cannot recover it: the next ones too)'
        return dict(action='bring the parts closer', pull=pads, maximum_mm=mm,
                    proposal=dict(proposal, words=proposal['words'] + alone))  # fmt: skip
    if entry['vias']:
        return dict(action='add a via in parallel',
                    proposal=dict(kind='via', pads=pads, annotation=None, reason=reason,
                                  words=f'a second via beside the one at {pads[0] if pads else entry["net"]}'))  # fmt: skip
    return dict(action='none of the actions pcbdc has fits this branch', proposal=None)


# ---- Part 6: proposals and the words for them ----


def expectation_words(item: Mapping[str, Any]) -> str:
    """'VDD impedance at 10 MHz <= 0.25 ohm', from spice's words for the limit."""
    from pcbdc.sim.spice import _limit_words

    return f'{item["params"]["node"]} {_limit_words(item["expect"], item["params"])}'


def shortfall_words(item: Mapping[str, Any], failing: bool) -> str:
    """What a branch's share is a share of: 'the impedance excess at 100 MHz', 'the slack used'."""
    if not failing:
        return 'the slack used'
    p, expect = item['params'], item['expect']
    if expect == 'impedance':
        where = (
            f'at {si(p["at_hz"], "Hz")}' if 'at_hz' in p else f'over {si(p["band"][0], "Hz")}..{si(p["band"][1], "Hz")}'
        )
        return f'the impedance excess {where}'
    return dict(below='the overshoot', above='the droop', reaches='the delay', settles='the settling time',
                value='the deviation', gain='the gain error', phase='the phase error',
                corner='the corner error')[expect]  # fmt: skip


def element_words(element: Element, partner: str | None, reference: str | None) -> str:
    """'the inductance between U5.3 and C12.1', 'the capacitance of 3V3 to GND'."""
    name = dict(L='inductance', R='resistance', C='capacitance')[element.kind]
    if element.kind == 'C':
        return f'the {name} of {element.net} to {reference or "ground"}'
    if partner:
        return f'the {name} between {element.pad} and {partner}'
    return f"the {name} in {element.pad}'s connection to {element.net}"


def budget_lines(report: Mapping[str, Any]) -> list[str]:
    """The budgets as text: per analysis its expectations with their slack, then one line per connection (two pads
    of one track give the same budget: it is shown once) with its layout terms and the line to paste, then the nets
    by criticality."""
    if report.get('unavailable'):
        return [f'{report["board"]}: no budgets: {report["unavailable"]}']
    lines = []
    for a in report['analyses']:
        at = f' at {a["at"]}' if a.get('at') else ''
        lines.append(f'{a["analysis"]} ({a["kind"]}{at}), worst corner {a.get("corner", "-")}, '
                     + ('models reviewed' if a['reviewed'] else f'models not reviewed: {a["not_reviewed"]}'))  # fmt: skip
        if a.get('unverified'):
            lines.append(f'  unverified: {a["unverified"]}')
            continue
        for e in a['expectations']:
            lines.append(
                f'  {e["words"]} ({e["id"]}): slack {_amount(e["margin"], e["unit"])}{_percent(e["fraction"])}'
            )
            lines += _connection_lines([b for b in a['budgets'] if b['id'] == e['id']])
        lines += _decoupling_lines(a.get('decoupling'))
        if a['left_out']:
            lines.append(f'  {len(a["left_out"])} unknowns left out of the first pass (bound {BOUNDS["first_pass"]})')
        for s in a.get('skipped', []):
            lines.append(f'  skipped {s["key"]}: {s["error"]}')
    if report['criticality']:
        lines.append('criticality (layout steps of 1 nH, 10 mohm or 10 pF before the tightest expectation fails):')
        lines += [f'  {c["net"]:16} {c["steps"]:8.1f}  via {c["element"]}' for c in report['criticality']]
    runs = report.get('runs', {})
    lines.append(f'{runs.get("ran", 0)} decks run, {runs.get("reused", 0)} reused; budgets are proposals: nothing '
                 'was added to the board')  # fmt: skip
    return lines


def _connection_lines(rows):
    """One line per connection: 'inductance U1.1 - C1.1 below 4.21 nH: within 13.0 mm ...' and its annotation."""
    shown, lines = {}, []
    for b in sorted(rows, key=lambda b: (b['kind'], b.get('value') or 0)):
        ends = ' - '.join(sorted(x for x in (b['pad'] or b['net'], b.get('partner')) if x))
        key = (b['kind'], ends)
        if key in shown:
            continue
        shown[key] = b
        name = dict(L='inductance', R='resistance', C='capacitance')[b['kind']]
        if b['status'] == 'no-limit':
            lines.append(f'    {name} {ends}: no limit up to {si(b["value"], b["unit"])} (the other paths carry it)')
            continue
        if b['status'] == 'skipped':
            lines.append(f'    {name} {ends}: skipped: {b["error"]}')
            continue
        if b['status'] != 'budget':
            lines.append(f'    {name} {ends}: fails already without it')
            continue
        terms = b.get('layout') or f'no layout terms: {b.get("missing")}'
        lines.append(f'    {name} {ends} below {si(b["value"], b["unit"])}: {terms}'
                     + ('' if b['reviewed'] else ' (models not reviewed)'))  # fmt: skip
        proposal = b.get('proposal') or {}
        if proposal.get('annotation'):
            lines.append(f'      {proposal["annotation"]}')
        elif proposal.get('words') and proposal['words'] != b.get('layout'):
            lines.append(f'      ({proposal["words"]})')
    return lines


def _decoupling_lines(found):
    """The answer of a supply-pin analysis to 'how far may its capacitors be': one line, then each declared limit."""
    if not found:
        return []
    pin = found['pin']
    if found['status'] == 'no-budget':
        return [f'  decoupling distance at {pin}: no limit found ({found["words"]})']
    if found['status'] == 'no-limit':
        return [f'  decoupling distance at {pin}: no limit up to {si(found["henries"], "H")} in its connection']
    if found['status'] != 'budget':
        return [f'  decoupling distance at {pin}: none: the expectation fails already with no copper at all']
    mm = found['maximum_mm']
    where = found['layout'] or f'no layout terms: {found["missing"]}'
    lines = [f'  decoupling distance at {pin}: its capacitors may sit up to '
             + (f'{mm:g} mm' if mm is not None else 'an unknown distance')
             + f' away ({si(found["henries"], "H")} in its connection: {where}; the return to ground is counted '
             'separately)' + ('' if found['reviewed'] else ' (models not reviewed)')]  # fmt: skip
    for d in found['declared']:
        verdict = '' if 'holds' not in d else (' holds it' if d['holds'] else ' is wider than the simulation allows')
        lines.append(f'    declared {d["id"]}: {d["other"]} within {d["maximum_mm"]:g} mm{verdict}')
    return lines


def attribution_lines(found: Mapping[str, Any], item: Mapping[str, Any]) -> list[str]:
    """An attribution as text: the row, then one line per branch with its share, the action and the proposal."""
    if found.get('unverified'):
        return [f'{found["id"]}: no attribution: {found["unverified"]}']
    failing = found.get('margin', 0) < 0
    head = (f'{found["id"]}: {found["expectation"]}: slack {_amount(found.get("margin"), found.get("unit", ""))}'
            f'{_percent(found.get("fraction"))} at {found.get("corner", "-")}')  # fmt: skip
    lines = [head + ('' if found['reviewed'] else f' (models not reviewed: {found["not_reviewed"]})')]
    for b in found['branches']:
        estimate = ' (an estimate)' if b['estimate'] else ''
        lines.append(
            f'  {b["words"]}{estimate} accounts for {b["share"] * 100:.0f} % of {shortfall_words(item, failing)}'
        )
        proposal = b.get('proposal') or {}
        lines.append(f'    -> {b["action"]}' + (f': {proposal["words"]}' if proposal.get('words') else ''))
        if proposal.get('annotation'):
            lines.append(f'    {proposal["annotation"]}')
    return lines


def _amount(margin, unit):
    if margin is None or not math.isfinite(margin):
        return 'none (not reached)'
    return si(margin, unit) if unit in ('V', 's', 'Hz', 'ohm') else f'{margin:.4g} {unit}'


def _percent(fraction):
    return f' ({fraction * 100:.0f} % of the limit)' if fraction is not None and math.isfinite(fraction) else ''


def write_proposals(path: Path, kind: str, board: str, found: Report) -> Path:
    """Write the proposals of a budget or attribution report as JSON (schema pcbdc-sim-proposals/1): the report as
    it is under `report`, and the proposals with an annotation line first under `proposals`."""
    proposals = found.get('proposals') or [b['proposal'] for a in found.get('attributions', [])
                                           for b in a.get('branches', []) if b.get('proposal')]  # fmt: skip
    data = dict(schema='pcbdc-sim-proposals/1', kind=kind, board=board,
                proposals=sorted(proposals, key=lambda p: p.get('annotation') is None), report=found)  # fmt: skip
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True, default=str))
    return path


def proposals_dir() -> Path:
    """Where `pcbdc sim` writes proposals: <cache>/sim/proposals."""
    return cache_root() / 'sim' / 'proposals'


# ---- Part 7: declared power loads against simulated currents ----
#
# A board declares its load currents by hand (power_load); they set copper widths. Where a transient analysis
# reaches a declared load's pin, the current into that pin is measured (a 0 V source in series with it, at the
# nominal corner) and compared with the declaration: average against the continuous current, peak against the
# peak. Inside LOAD_BAND of the declaration it confirms it; above, the row is a Soft warning naming both; below,
# it is unverified (the part may have no model and draw nothing in the simulation). Nothing is changed.


def load_rows(board: Board, only: Iterable[str] | None = None, runner: Runner | None = None) -> list[Report]:
    """One advisory row per (declared load, transient analysis that reaches its pin)."""
    from pcbdc.annotations import ALL
    from pcbdc.sim import spice

    loads = (board.intent.get('power') or {}).get('loads') or []
    if not loads:
        return []
    graph, analyses = analyses_of(board, only)
    solver = spice.find()
    rows = []
    for name, items in analyses.items():
        if items[0]['analysis']['kind'] != 'transient':
            continue
        evaluate = NetlistEvaluator(graph, items, runner or (Runner(solver) if solver else None))
        plan = evaluate.plan()
        for load in loads:
            check = graph.pin(load['pin'])
            pad = f'{load["pin"].rpartition(".")[0]}.{check["pads"][0]}' if check.get('pads') else None
            if pad is None or check.get('node') not in plan.laid:
                continue
            mode = items[0]['analysis']['mode']['name']
            declared = load['modes'].get(mode) or load['modes'].get(ALL) or max(
                load['modes'].values(), key=lambda m: m['peak_a'])  # fmt: skip
            rows.append(_load_row(load['pin'], pad, name, declared, evaluate, solver))
    return rows


def _load_row(pin, pad, analysis, declared, evaluate, solver):
    row = dict(id=f'power-load:{pin}:{analysis}', cls='soft', evidence=dict(pin=pin, analysis=analysis,
                                                                          declared=declared, band=LOAD_BAND))  # fmt: skip
    if solver is None:
        from pcbdc.sim.spice import not_found

        return dict(row, status='unverified', reason=not_found())
    plan = evaluate.plan(currents=[pad])
    try:
        result = evaluate.runner.run([plan.deck(plan.corners()[0])], [plan.saved()])[0]
    except SimulationError as error:
        return dict(row, status='unverified', reason=str(error))
    t, i = result['scale'], result['vectors'].get(plan.names.node(plan.current_node(pad)).lower(), [])
    if len(t) < 2 or len(i) != len(t):
        return dict(row, status='unverified', reason=f'no current at {pin} in the result')
    average = sum((i[k] + i[k + 1]) / 2 * (t[k + 1] - t[k]) for k in range(len(t) - 1)) / (t[-1] - t[0])
    peak = max(i, key=abs)
    row['evidence'].update(average_a=average, peak_a=peak)
    words = (f'{pin} draws {si(average, "A")} on average, {si(peak, "A")} at its peak in {analysis}; declared '
             f'{si(declared["continuous_a"], "A")}, peak {si(declared["peak_a"], "A")}')  # fmt: skip
    low, high = LOAD_BAND
    if average > high * declared['continuous_a'] or abs(peak) > high * declared['peak_a']:
        return dict(row, status='fail', reason=f'{words}: above the declared budget, which sets its copper widths; '
                    f'check power_load({pin!r}, ...) (a Soft finding: the models may be incomplete)')  # fmt: skip
    if average < low * declared['continuous_a']:
        return dict(row, status='unverified', reason=f'{words}: too little to confirm the declaration (does the '
                    'part have a model that draws current?)')  # fmt: skip
    return dict(row, status='pass', reason=f'{words}: within {low:g}..{high:g} x the declaration, which it confirms')


# ---- Part 8: the command line ----


def main(argv: Sequence[str] | None = None, prog: str = 'pcbdc sim') -> int:
    """`pcbdc sim BOARD [--analysis NAME] [--json] [--layout PATH] [--budgets]`: one line per expectation, then the
    load cross-check rows; with --layout the attribution of every row that fails or has little slack; with
    --budgets the budgets instead. Exit status 1 when a hard row does not pass (budgets: 0)."""
    from pcbdc.sim import spice

    parser = argparse.ArgumentParser(prog=prog, description='Simulate the declared analyses of a board with ngspice.')
    parser.add_argument('board')
    parser.add_argument('--analysis', action='append', metavar='NAME', help='only this analysis (repeatable)')
    parser.add_argument('--json', action='store_true', help='print the rows as JSON')
    parser.add_argument(
        '--layout', metavar='PATH', help='evaluate on the copper of this saved board (.kicad_pcb or run seed directory)'
    )
    parser.add_argument(
        '--budgets', action='store_true', help='before layout: how much copper each connection may have'
    )
    args = parser.parse_args(argv)
    if args.budgets:
        return _budgets_command(args)
    rows = spice.run(args.board, only=args.analysis, layout=args.layout)
    board = _built(args.board)
    extra = load_rows(board, args.analysis) if args.layout is None else []
    attributions = _attributions(board, rows, args) if args.layout is not None else []
    if args.json:
        print(json.dumps(dict(rows=rows, loads=extra, attributions=attributions) if extra or attributions else rows,
                         indent=2, sort_keys=True, default=str))  # fmt: skip
    else:
        for line in summary(rows) + [f'{r["status"].upper():10} {r["id"]}  {r["reason"]}' for r in extra]:
            print(line)
        items = analyses_of(board, args.analysis)[1] if attributions else {}
        by_id = {i['id']: i for found in items.values() for i in found}
        for found in attributions:
            print('\n'.join(attribution_lines(found, by_id[found['id'].partition(':layout:')[0]])))
    hard = {r['id'] for r in board.intent['requirements'] if r['cls'] == 'hard'}
    return 1 if any(r['status'] != 'pass' and r['id'].partition(':layout:')[0] in hard for r in rows) else 0


def summary(rows: Iterable[Report]) -> list[str]:
    """One line per row: status, id, and what was measured or why it is unverified."""
    rows = list(rows)
    lines = [f'{r["status"].upper():10} {r["id"]}  {r["reason"]}' for r in rows]
    counts = {s: sum(r['status'] == s for r in rows) for s in ('pass', 'fail', 'unverified')}
    return lines + [f'{len(rows)} expectations: ' + ', '.join(f'{n} {s}' for s, n in counts.items())]


def _built(name):
    from pcbdc.project import Project

    project = Project.open()
    with project.activate():
        return project.module(name).build()


def _budgets_command(args):
    from pcbdc.project import Project

    project = Project.open()
    with project.activate():
        board = project.module(args.board).build()
        found = budgets(board, args.analysis)
    path = write_proposals(proposals_dir() / f'{board.name}-budgets.json', 'budgets', board.name, found)
    if args.json:
        print(json.dumps(found, indent=2, sort_keys=True, default=str))
    else:
        print('\n'.join(budget_lines(found)))
        print(f'proposals: {path}')
    return 0


def _attributions(board, rows, args):
    """The attribution of every layout row that fails or keeps less than LOW_SLACK of its limit, with the
    proposals written beside the other proposals."""
    from pcbdc.sim import spice
    from pcbdc.sim.extract import read_layout

    chosen = [r for r in rows if needs_attribution(r)]
    solver = spice.find()
    if not chosen or solver is None:
        return []
    layout = read_layout(args.layout, board.stackup.to_dict(), board.intent)
    graph, analyses = analyses_of(board, args.analysis)
    items = [i for found in analyses.values() for i in found]
    runner, facts = Runner(solver), Facts.of_board(board, graph)
    by_analysis = {i['id']: analyses[i['analysis']['name']] for i in items}
    found = [attribute(graph, by_analysis[r['id'].partition(':layout:')[0]], layout, r, runner, facts) for r in chosen]
    write_proposals(proposals_dir() / f'{board.name}-layout-{layout.sha256[:12]}.json', 'attribution', board.name,
                    dict(attributions=found))  # fmt: skip
    return found


def needs_attribution(row: Mapping[str, Any], threshold: float = LOW_SLACK) -> bool:
    """Whether a layout row is attributed: it fails, or passes with less than `threshold` of its limit as slack."""
    slack = (row.get('evidence') or {}).get('slack') or {}
    if row['status'] == 'fail':
        return True
    return row['status'] == 'pass' and slack.get('fraction') is not None and slack['fraction'] < threshold


def attribute_design(design: Report, board: Path | str, rows: Sequence[Report], threshold: float) -> list[Report]:
    """For the run's layout stage: the attribution of each given layout row of a compiled design on its saved board
    (rows chosen by the caller), with Facts from the design where a Board would give them."""
    from pcbdc.sim import spice
    from pcbdc.sim.extract import load, plating

    intent = json.loads(design.get('intent_json') or '{}')
    solver = spice.find()
    if solver is None or not rows:
        return []
    layout = load(board, intent['cross_section'], plating_m=plating(intent))
    graph, analyses = analyses_of(design)
    by_id = {i['id']: found for found in analyses.values() for i in found}
    runner, facts, out = Runner(solver), Facts.of_design(design, graph), []
    for row in rows:
        base = row['id'].partition(':layout:')[0]
        found = attribute(graph, by_id[base], layout, row, runner, facts)
        item = next(i for i in by_id[base] if i['id'] == base)
        out.append(dict(found, lines=attribution_lines(found, item)))
    return out
