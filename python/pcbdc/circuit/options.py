# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Variants of a board: other parts fitted at named references (what if), and build options, the states a board
is configured into by hand after assembly.

Both are mutations of the evaluation input, as a population variant's netlist is: each gives a changed copy of the
netlist (or of a system), so every contract, mode, clearance and system row sees the variant through the one graph
and no evaluator knows about either.

What if another part were fitted? The device model and fitted identity at each named reference become the
substitute's, so its pinout, limits and height reach every row and its evidence decides the claims. Each
substitution adds one row circuit:substitute:<REF> on its fit to the land pattern.

    rows = findings(board, substitute={'Q1': OTHER_FET})             # a Part, a Device or a Substitute
    data = report.collect(board, substitute={'Q1': OTHER_FET})       # data['substitution']: the parts and the changes

A build option is a board delivered in one state and configured afterwards: jumpers closed or cut, parts fitted or
taken off, parts soldered to lands (an attached part is a Substitute on a land).

    board.circuit.option('ntc-b3435', attach={'J_NTC': NTC_B3435}, reason='10k B3435 thermistor on the land')
    board.circuit.option('ntc-b3950', closed=('SJ_A', 'SJ_B'), attach={'J_NTC': NTC_B3950})
    board.circuit.option('wrong-part', closed=('SJ_A', 'SJ_B'), attach={'J_NTC': NTC_B3435}, forbidden='hot cutoff 65 C')
    board.circuit.exclusive('SJ_FIX', 'J_NTC', reason='the fixed resistor and a thermistor cannot both set TS')

The option as-delivered always exists (every jumper in its default state, nothing attached). Every declaration is
evaluated in every option, except those scoped to other options (options=); per row id the worst row of the options
that are not forbidden counts, as the worst of the population variants does. The row's reason names the option and
its evidence holds each option's status and figures. A forbidden option is evaluated too: its row
circuit:option:<name> is a hazard to label on the silkscreen and states what fails there. Each option has a row on
its own fit.

Parts
  1. What-if substitution: Substitute, substitute, the row on a substitute's fit, compare
  2. Declaring build options: option, exclusive, and their stored form
  3. A netlist in one option (configure), and the rows of every option combined (across, combine)
  4. The rows of the options themselves: fit, hazard, exclusive
  5. sweep: every combination of a small group of jumpers
  6. Report sections: options, option rows
"""

from __future__ import annotations

import copy
import itertools
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar

from pcbdc.board import DesignError
from pcbdc.circuit.contracts import is_kind, row
from pcbdc.circuit.devices import Device, _label
from pcbdc.circuit.graph import RANK, Graph, Netlist, pads_text, settle, worst
from pcbdc.circuit.graph import part as netlist_part
from pcbdc.circuit.kinds import default_device
from pcbdc.circuit.spec import BASELINE, EVALUATORS, evaluator, extension, report_section
from pcbdc.circuit.system import System
from pcbdc.project import authored_at

if TYPE_CHECKING:
    from pcbdc.board import Board, Report, RequirementClass
    from pcbdc.circuit.graph import Names
    from pcbdc.circuit.spec import Spec
    from pcbdc.functions import Part

Fittable: TypeAlias = 'Device | Part | Substitute'  # what may be fitted or attached: a device model or a part
_T = TypeVar('_T')

KEY = 'circuit_options'
DEFAULT = 'as-delivered'
_CHANGES = ('closed', 'open', 'fit', 'unfit', 'attach')
SUBSTITUTES_KEY = 'circuit_substitutes'
FIGURES = (
    'value',
    'ohms',
    'farads',
    'seconds',
    'height_mm',
    'margins',
)  # the numbers of a check that a comparison shows


# ---- Part 1: what-if substitution ----


@dataclass(frozen=True)
class Substitute:
    """A part to fit in place of another: its device model (with the evidence for it) and its fitted identity. mpn,
    lcsc, manufacturer default to those of the evidence; footprint: the land pattern it needs, compared with the
    board's; value: the part value, default the board's (it sets a resistor's default ohms)."""

    device: Device
    mpn: str | None = None
    lcsc: str | None = None
    manufacturer: str | None = None
    footprint: str | None = None
    value: str | None = None

    @property
    def identity(self) -> dict[str, str]:
        """{manufacturer, mpn, lcsc} as fitted: as stated, else from the evidence."""
        evidence = self.device.evidence
        found = dict(
            manufacturer=self.manufacturer or (evidence and evidence.manufacturer),
            mpn=self.mpn or (evidence and evidence.mpn),
            lcsc=self.lcsc or (evidence and evidence.lcsc and evidence.lcsc[0]),
        )
        return {k: v for k, v in found.items() if v}

    @classmethod
    def of(cls, part: Fittable) -> Substitute:
        """A Substitute as it is; a Device; or a Part of the library: its device model (or its kind's default),
        footprint and value."""
        if isinstance(part, cls):
            return part
        if isinstance(part, Device):
            return cls(part)
        device = part.device or default_device(part.kind, part.pads)
        if device is None:
            raise DesignError(f'Substitute {part.value}: the part has no device model')
        return cls(device, footprint=part.footprint, value=part.value)

    @property
    def name(self) -> str:
        return _label(self.identity) or self.value or self.device.kind

    def record(self) -> Report:
        evidence = self.device.evidence
        return dict(
            name=self.name,
            **self.identity,
            footprint=self.footprint,
            package=evidence and evidence.package,
            kind=self.device.kind,
            pads=self.device.pads(),
        )


def substitute(table: Mapping[str, Fittable] | Substitution | None) -> Substitution | None:
    """The substitution of a table {REF: Part, Device or Substitute}: a mutation for Netlists and Systems
    (testing.flips, system.on), and what findings(), netlists() and report.collect() take as substitute=. A
    Substitution, or None, is returned as it is."""
    return table if isinstance(table, Substitution) or table is None else Substitution(table)


class Substitution:
    """substitute(table): {key: part} with a key REF, or BOARD/REF (a board by name), or PATH/REF (an instance path
    of a system, matched from its end as the system mutations are). Called on a Netlist or a System it gives a
    changed copy; a row source that is neither is returned as it is. used: the keys that named a part."""

    def __init__(self, table: Mapping[str, Fittable]) -> None:
        self.table, self.used = {str(key): Substitute.of(part) for key, part in table.items()}, set()

    def __call__(self, subject: _T) -> _T:
        if isinstance(subject, Netlist):
            return self._netlist(subject.copy(), subject.board)[0]
        if isinstance(subject, System):
            changed = subject.copy()
            self._system(changed, changed)
            return changed
        return subject

    def _netlist(self, netlist, where):
        """Fit the substitutes the table names in the netlist (changed in place); the items of their fit rows."""
        items = []
        for ref, part in netlist.parts.items():
            keys = [key for key in self.table if _named(key, f'{where}/{ref}')]
            if len(keys) > 1:
                raise DesignError(f'Substitution: {where}/{ref} is named by {", ".join(keys)}')
            if keys:
                sub = self.table[keys[0]]
                self.used.add(keys[0])
                items.append(
                    dict(
                        id=f'circuit:substitute:{ref}',
                        ref=ref,
                        substitute=sub.record(),
                        replaces=dict(value=part['value'], footprint=part['footprint'], fitted=part['fitted']),
                    )
                )
                netlist.devices[ref] = sub.device
                part.update(
                    value=sub.value or part['value'],
                    fitted=dict(sub.identity, origin='substitute') if sub.identity else None,
                )
        if items:
            netlist.declarations[SUBSTITUTES_KEY] = [*netlist.declarations.get(SUBSTITUTES_KEY, ()), *items]
        return netlist, items

    def _system(self, system, top, prefix=''):
        """Fit the substitutes in every board instance of a (copied) system; their fit rows are the top system's."""
        for name, member in system.members.items():
            path = prefix + name
            if isinstance(member.source, System):
                self._system(member.source, top, path + '/')
                continue
            member.source, items = self._netlist(member.source, path)
            for item in items:
                ref = f'{path}/{item["ref"]}'
                top.declare(
                    SUBSTITUTES_KEY,
                    f'circuit:substitute:{ref}',
                    'hard',
                    f'{ref}: {item["substitute"]["name"]} fitted in its place',
                    **{**{k: v for k, v in item.items() if k != 'id'}, 'ref': ref},
                )

    def check(self, result: _T) -> _T:
        """result, once every key has named a part; else a DesignError that names the keys."""
        unused = sorted(set(self.table) - self.used)
        if unused:
            raise DesignError(f'Substitution: {", ".join(unused)} name no part')
        return result

    def record(self) -> dict[str, Report]:
        return {key: sub.record() for key, sub in self.table.items()}


def _named(key, where):
    """Whether a table key (REF, or BOARD/REF, PATH/REF) names the part `where` (BOARD/REF; in a system PATH/REF)."""
    return f'/{where}'.endswith(f'/{key}')


@evaluator(SUBSTITUTES_KEY)
def evaluate_substitutes(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per substituted part: the substitute's footprint is the board's land pattern (fail when it differs;
    unverified when it states none) and its device's pads are pads of it. Its pinout, limits and height are judged by
    every other row, through the graph."""
    rows = []
    for item in items:
        ref, sub, old = item['ref'], item['substitute'], item['replaces']
        part = graph.parts[ref]
        fitted, board = part['populated'], part['footprint']
        checks = [
            dict(
                what='fitted',
                ref=ref,
                status='pass',
                note=f'{ref}: {sub["name"]} in place of {_label(old["fitted"]) or old["value"]}'
                + ('.' if fitted else ', not fitted in this variant.'),
            )
        ]
        if fitted and sub['footprint'] is None:
            reason = (
                f'{ref}: {sub["name"]} states no footprint'
                + (f' (package {sub["package"]})' if sub['package'] else '')
                + f' to compare with the land pattern {board}: state it with Substitute(..., footprint=...)'
            )
            checks.append(
                dict(
                    what='footprint',
                    ref=ref,
                    expected=board,
                    status='unverified',
                    reason=reason,
                    unverified=[dict(ref=ref, reason=reason)],
                )
            )
        elif fitted:
            fits = sub['footprint'] == board
            checks.append(
                dict(
                    what='footprint',
                    ref=ref,
                    expected=board,
                    found=sub['footprint'],
                    status='pass' if fits else 'fail',
                    **(
                        dict(note=f'Same footprint {board}.')
                        if fits
                        else dict(
                            reason=f'{ref}: {sub["name"]} needs the footprint {sub["footprint"]}, the board has {board}: it does not fit the land pattern'
                        )
                    ),
                )
            )
        extra = sorted(set(sub['pads']) - set(part['pads']), key=str)
        if fitted and extra:
            checks.append(
                dict(
                    what='pads',
                    ref=ref,
                    status='fail',
                    reason=(
                        f'{ref}: {sub["name"]} has {pads_text(extra)} that the land pattern of {ref} lacks ({", ".join(part["pads"])})'
                    ),
                )
            )
        rows.append(row(graph, item['id'], checks, substitute=sub, replaces=old))
    return rows


def compare(before: Iterable[Report], after: Iterable[Report]) -> list[Report]:
    """The rows whose status or figures differ between two sets of rows (each may carry `subject`): [{subject, id,
    before: {status, figures}, after: {status, figures}, reason}], in the order of `after`; a row on one side only
    has status 'absent' on the other. reason: the row's reason where it stands after (else before)."""
    key = lambda found: (found.get('subject'), found['id'])
    old, new = ({key(found): found for found in rows} for rows in (before, after))
    state = lambda found: (
        dict(status=found['status'], figures=figures(found)) if found else dict(status='absent', figures='')
    )
    return [
        dict(
            subject=k[0],
            id=k[1],
            before=state(old.get(k)),
            after=state(new.get(k)),
            reason=(new.get(k) or old[k])['reason'],
        )
        for k in dict.fromkeys([*new, *old])
        if state(old.get(k)) != state(new.get(k))
    ]


def figures(found: Report) -> str:
    """The numbers a row's checks judged, as one string: per check its value ('0.1..0.2 V', '10.66 us'), else the
    figures it holds (ohms 10000, farads 1e-10, ...)."""
    return '; '.join(
        str(check['value'])
        if check.get('value') not in (None, '')
        else '; '.join(f'{key} {check[key]}' for key in FIGURES[1:] if check.get(key) is not None)
        for check in found['evidence'].get('checks', ())
        if any(check.get(key) is not None for key in FIGURES)
    )


# ---- Part 2: declaring build options ----


@extension('option')
def option(
    scope: Spec | System,
    name: object,
    *,
    closed: Names = (),
    open: Names = (),
    fit: Names = (),
    unfit: Names = (),
    attach: Mapping[str | tuple[str, str], Fittable] | None = None,
    variant: str | None = None,
    forbidden: str | None = None,
    reason: str = '',
    cls: RequirementClass | None = None,
) -> str:
    """Declare a build option of a board (or of a system, in PATH/REF names): jumpers closed= and open= (kind jumper;
    REF.MEMBER of an array), parts fitted (fit=) or taken off (unfit=) by hand, parts attached ({land reference or
    (net or pad, net or pad): Device, Part or Substitute}) and the machine-assembly variant it applies to.
    forbidden: why it must not be built; it is evaluated anyway and its row is a hazard to label. Every declaration
    is evaluated in every option unless scoped (options=). Returns the row id circuit:option:<name>."""
    name = str(name)
    if (
        not name
        or set(name) & set('./@:+~ ')
        or (name == DEFAULT and (any((closed, open, fit, unfit, attach)) or variant or forbidden))
    ):
        raise DesignError(
            f'option {name!r}: a name without . / @ : + ~ or spaces; {DEFAULT} (every jumper as delivered) takes a reason only'
        )
    item = declaration(
        name,
        closed=closed,
        open=open,
        fit=fit,
        unfit=unfit,
        attach=attach,
        variant=variant,
        forbidden=forbidden,
        reason=reason,
        scope=scope,
    )
    if set(item['closed']) & set(item['open']):
        raise DesignError(f'option {name}: {", ".join(set(item["closed"]) & set(item["open"]))} both closed and open')
    text = (
        f'Option {name}: {_describe(item)}'
        + (f': {reason}' if reason else '')
        + (f'. Forbidden: {forbidden}' if forbidden else '')
    )
    return scope.declare(
        KEY,
        f'circuit:option:{name}',
        cls or ('unknown' if forbidden else 'hard'),
        text,
        options=[name],
        source=authored_at(),
        **item,
    )


@extension('exclusive')
def exclusive(
    scope: Spec | System, *conditions: str | Sequence[str], reason: str = '', cls: RequirementClass = 'hard'
) -> str:
    """At most one of these may hold in an option that is not forbidden: a jumper reference (closed), or the land or
    the pair of an attachment (something attached there). Declared options that meet two fail this row unless they
    are declared forbidden. Returns the row id circuit:exclusive:<a+b>."""
    if len(conditions) < 2:
        raise DesignError('exclusive needs two conditions or more')
    named = [
        between([_end(scope, end) for end in c]) if isinstance(c, (tuple, list)) else scope.ref(c) for c in conditions
    ]
    return scope.declare(
        KEY,
        f'circuit:exclusive:{"+".join(named)}',
        cls,
        f'{" / ".join(named)}: at most one in an option' + (f': {reason}' if reason else ''),
        exclusive=named,
        reason=reason,
        source=authored_at(),
    )


def declaration(
    name: str,
    *,
    closed: Names = (),
    open: Names = (),
    fit: Names = (),
    unfit: Names = (),
    attach: Mapping[str | tuple[str, str], Fittable] | None = None,
    variant: str | None = None,
    forbidden: str | None = None,
    reason: str = '',
    scope: Spec | System | None = None,
) -> Report:
    """The stored form of an option: references and nets as `scope` translates them (None: as given)."""
    ref = (lambda r: str(r)) if scope is None else scope.ref
    return dict(
        name=name,
        closed=[ref(r) for r in _names(closed)],
        open=[ref(r) for r in _names(open)],
        fit=[ref(r) for r in _names(fit)],
        unfit=[ref(r) for r in _names(unfit)],
        attach=[attachment(scope, key, part) for key, part in (attach or {}).items()],
        variant=variant,
        forbidden=forbidden,
        reason=reason,
    )


def attachment(scope: Spec | System | None, key: str | Sequence[str], part: Fittable) -> Report:
    """One attached part as stored: at a land (key: a part reference) or between two nets or pads (key: a pair);
    part: a Device, a library Part or a Substitute (its fitted identity and value)."""
    sub = Substitute.of(part)
    if isinstance(key, (tuple, list)):
        ends = [_end(scope, end) for end in key]
        if len(sub.device.pads()) != 2:
            raise DesignError(f'attach between {", ".join(ends)}: a two-pad part')
        at, ref = None, between(ends)
    else:
        ends, at = None, scope.ref(key) if scope is not None else str(key)
        ref = at
    return dict(
        ref=ref,
        at=at,
        ends=ends,
        device=sub.device.to_dict(),
        fitted=sub.identity or None,
        value=sub.value,
        name=sub.name,
    )


def between(ends: Sequence[str]) -> str:
    """The reference of a part attached between two nets or pads: NET_A~NET_B (a dot becomes _), under the instance
    path of both in a system."""
    path = {end.rpartition('/')[0] for end in ends}
    if len(path) != 1 or len(ends) != 2:
        raise DesignError(f'attach between {", ".join(ends)}: two nets or pads of one board')
    prefix = path.pop()
    return (prefix + '/' if prefix else '') + '~'.join(end.rpartition('/')[2] for end in ends).replace('.', '_')


def _describe(item):
    """'SJ_A, SJ_B closed; NTC-B3435 at J_NTC' of an option."""
    said = [f'{", ".join(item[state])} {state}' for state in ('closed', 'open') if item[state]]
    said += [
        f'{", ".join(item[state])} {word}'
        for state, word in (('fit', 'fitted by hand'), ('unfit', 'taken off'))
        if item[state]
    ]
    said += [
        f'{a["name"]} at {a["at"]}' if a['at'] else f'{a["name"]} between {" and ".join(a["ends"])}'
        for a in item['attach']
    ]
    said += [f'variant {item["variant"]}'] if item.get('variant') else []
    return '; '.join(said) or 'every jumper in its default state, nothing attached'


def _names(values):
    return [values] if isinstance(values, str) else list(values or ())


def _end(scope, end):
    """A net, or a pad REF.PAD, between which a part is attached."""
    if scope is None:
        return str(end)
    try:
        return scope.net(end)
    except DesignError:
        return scope.pin(end)


# ---- Part 3: a netlist in one option, and the rows of every option combined ----


def configure(netlist: Netlist, item: Report | None) -> Netlist:
    """A copy of a netlist in an option (a declaration, or None: as delivered), Netlist.option set."""
    changed = netlist.copy()
    changed.option = item['name'] if item else DEFAULT
    if item:
        _apply(changed, item)
    return changed


def configure_system(system: System, item: Report) -> System:
    """A copy of a system in an option whose names are PATH/REF and PATH/NET: each instance's netlist in its part."""
    changed = system.copy()
    changed.in_option = item['name']
    local = {}
    for state in _CHANGES[:4]:
        for ref in item[state]:
            netlist, name = changed._local(ref, 'part')
            local.setdefault(id(netlist), (netlist, declaration(item['name'])))[1][state].append(name)
    for attached in item['attach']:
        netlist, _ = changed._local(attached['ref'], 'part' if attached['at'] else 'net')
        local.setdefault(id(netlist), (netlist, declaration(item['name'])))[1]['attach'].append(attached)
    for netlist, part_of in local.values():
        _apply(netlist, part_of)
    return changed


def scoped(item: Mapping[str, Any], option: str | None) -> bool:
    """Whether a declaration is asked in an option (None: as delivered)."""
    return not item.get('options') or (option or DEFAULT) in item['options']


def configured(netlist: Netlist, intent: Mapping[str, Any]) -> bool:
    """Whether a netlist is to be evaluated option by option: the board declares options, or scopes a declaration."""
    return bool(netlist.options) or any(
        item.get('options') for key in EVALUATORS for item in (*intent.get(key, ()), *netlist.declarations.get(key, ()))
    )


def chosen(netlist: Netlist) -> list[tuple[str, Report | None]]:
    """[(name, declaration or None)] of the options a netlist is evaluated in: as delivered first, then those declared
    for its variant, for every variant, or for a variant the board does not have (their row says so)."""
    return [(DEFAULT, netlist.options.get(DEFAULT))] + [
        (name, item)
        for name, item in netlist.options.items()
        if name != DEFAULT
        and (item.get('variant') in (None, netlist.variant) or item['variant'] not in netlist.variants)
    ]


def across(
    netlist: Netlist, intent: Mapping[str, Any], rows_of: Callable[[Netlist, Mapping[str, Any]], list[Report]]
) -> list[Report]:
    """The rows of a netlist in each of its options (rows_of(configured netlist, intent)), combined: per id the worst
    row of the options that are not forbidden, its reason led by the option, evidence['options'] {option: {status,
    figures}}; a forbidden option's own row as its hazard. A declaration scoped to an option the board does not
    declare fails."""
    evaluated = [(name, item, rows_of(configure(netlist, item), intent)) for name, item in chosen(netlist)]
    known = {DEFAULT, *netlist.options}
    stray = [
        (key, item)
        for key in EVALUATORS
        for item in (*intent.get(key, ()), *netlist.declarations.get(key, ()))
        if set(item.get('options') or ()) - known and not set(item['options']) & known
    ]
    graph = Graph(netlist) if stray else None
    return combine(evaluated) + [
        row(
            graph,
            item['id'],
            [
                dict(
                    what='options',
                    status='fail',
                    reason=(
                        f'{item["id"]} is asked in options {", ".join(item["options"])}, which are not declared: declare them with board.circuit.option(...)'
                    ),
                )
            ],
        )
        for _, item in stray
    ]


def combine(evaluated: Iterable[tuple[str, Report | None, list[Report]]]) -> list[Report]:
    """[(option, declaration or None, rows)] -> the combined rows (see across)."""
    by_id, everywhere = {}, sum(not (item or {}).get('forbidden') for _, item, _ in evaluated)
    for name, item, rows in evaluated:
        for found in rows:
            by_id.setdefault(found['id'], []).append((name, item or {}, found))
    combined = []
    for id, found in by_id.items():
        summary = {
            name: dict(
                status=r['status'],
                figures=figures(r),
                **({'forbidden': True} if item.get('forbidden') else {}),
                **{'table': c['table'] for c in r['evidence'].get('checks', ())[:1] if c.get('table')},
            )
            for name, item, r in found
        }
        allowed = [(name, r) for name, item, r in found if not item.get('forbidden')]
        if not allowed:
            continue
        name, shown = max(allowed, key=lambda pair: RANK[pair[1]['status']])
        also = [other for other, r in allowed if other != name and r['status'] == shown['status'] != 'pass']
        same = len(allowed) == everywhere > 1 and len({(r['status'], r['reason']) for _, r in allowed}) == 1
        reason = (
            shown['reason']
            if same
            else f'Option {name}: {shown["reason"]}'
            + (f' Also {shown["status"]} in {", ".join(also)}.' if also else '')
        )
        combined.append(dict(shown, reason=reason, evidence=dict(shown['evidence'], option=name, options=summary)))
    for name, item, rows in evaluated:
        if item and item.get('forbidden'):
            combined.append(_hazard(name, item, rows))
    return combined


def _hazard(name, item, rows):
    """The row of a forbidden option: its own fit, and what fails or is unverified when it is built anyway."""
    own = next(r for r in rows if r['id'] == item['id'])
    bad = [
        r
        for r in rows
        if r['status'] != 'pass' and r['id'] != BASELINE and not set(r['id'].split(':')) & {'option', 'exclusive'}
    ]
    said = ' '.join(f'{r["id"]} {r["status"]}: {r["reason"]}' for r in bad) or 'every row passes.'
    evidence = dict(
        own['evidence'],
        option=name,
        options={name: dict(status=own['status'], figures='', forbidden=True)},
        hazard=dict(
            forbidden=item['forbidden'], rows={r['id']: dict(status=r['status'], figures=figures(r)) for r in rows}
        ),
    )
    if own['status'] == 'fail':
        return dict(own, evidence=evidence)
    return dict(
        own,
        status='unverified',
        evidence=evidence,
        reason=(f'Option {name} is forbidden ({item["forbidden"]}): label it on the silkscreen. Built anyway: {said}'),
    )


def _jumper(netlist, ref, state):
    """Set a jumper (or a jumper member REF.MEMBER of an array) to a state; anything else stays as it is."""
    name, _, member = ref.partition('.')
    device = netlist.devices.get(name)
    if device is None:
        return
    props = copy.deepcopy(device.props)
    target = props if not member else props.get('members', {}).get(member)
    if target is None or (target.get('kind') if member else device.kind) != 'jumper':
        return
    (target['props'] if member else target)['state'] = state
    netlist.devices[name] = Device(device.kind, device.roles, props, device.evidence, device.height_mm)


def _apply(netlist, item):
    """The option's changes on a netlist, in place, in the netlist's own names. What does not fit (a closed part that
    is no jumper, an attachment on a fitted part) is left for the option's row to report."""
    for state in ('closed', 'open'):
        for ref in item[state]:
            _jumper(netlist, ref, state)
    for state, populated in (('fit', True), ('unfit', False)):
        for ref in item[state]:
            if ref in netlist.parts:
                netlist.parts[ref]['populated'] = populated
    for attached in item['attach']:
        device, ref = Device.from_dict(attached['device']), attached['ref'].rpartition('/')[2]
        if attached['at'] is None:
            ends = [end.rpartition('/')[2] for end in attached['ends']]
            nets = [
                netlist.parts[end.rpartition('.')[0]]['pads'].get(end.rpartition('.')[2]) or end
                if end.rpartition('.')[0] in netlist.parts
                else end
                for end in ends
            ]
            netlist.parts[ref] = netlist_part(
                attached['value'] or attached['name'], dict(zip(device.pads(), nets)), populated=False
            )
        record = netlist.parts.get(ref)
        if record is None:
            continue
        record['attached'] = dict(kind=getattr(netlist.devices.get(ref), 'kind', None), populated=record['populated'])
        netlist.devices[ref] = device
        record.update(
            populated=True,
            value=attached['value'] or record['value'],
            fitted=attached['fitted'] and dict(attached['fitted'], origin='attached'),
        )


# ---- Part 4: the rows of the options themselves ----


@evaluator(KEY)
def evaluate(graph: Graph, items: Iterable[Report]) -> list[Report]:
    """One row per option (its jumpers are jumpers, the parts it fits and takes off exist, what it attaches fits its
    land) and per exclusion, on the graph of the netlist configured in that option."""
    netlist = graph.netlists.get('')
    declared = netlist.options if netlist is not None else {}
    return [
        _exclusive(graph, item, declared) if 'exclusive' in item else _option(graph, declared.get(item['name'], item))
        for item in items
    ]


def _option(graph, item):
    checks = []
    netlist = graph.netlists.get('')
    if item.get('variant') and netlist is not None and item['variant'] not in netlist.variants:
        checks.append(
            dict(
                what='variant',
                status='fail',
                reason=f'option {item["name"]} names variant {item["variant"]}, which the board does not '
                f'have ({", ".join(netlist.variants) or "no assembly variants"})',
            )
        )
    for state in ('closed', 'open'):
        for ref in item[state]:
            kind = is_kind(graph, ref, 'jumper')
            checks.append(
                kind
                if kind['status'] != 'pass'
                else dict(what='jumper', ref=ref, state=state, status='pass', note=f'{ref} {state}.')
            )
    for ref in item['fit']:
        checks.append(settle(dict(what='fit', ref=ref, note=f'{ref} fitted by hand.'), [graph.claim(ref)]))
    checks += [dict(graph.unfitted(ref), note=f'{ref} taken off.') for ref in item['unfit']]
    for attached in item['attach']:
        ref = attached['ref']
        record, check = graph.parts.get(ref, {}), dict(what='attach', ref=ref, part=attached['name'])
        before, pads = (
            record.get('attached', {}),
            sorted(set(Device.from_dict(attached['device']).pads()) - set(record.get('pads', {}))),
        )
        if before.get('populated') and before.get('kind') != 'land':
            kind = before.get('kind')
            checks.append(
                dict(
                    check,
                    status='fail',
                    reason=(
                        f'{ref} is fitted with a {kind}: attach= puts a part on an empty land (kind land) or on a part left unfitted'
                        if kind
                        else f"{ref} is fitted and has no device model: an empty land is declared with board.device('{ref}', land(...))"
                    ),
                )
            )
        elif pads:
            checks.append(
                dict(
                    check,
                    status='fail',
                    reason=f'{ref}: {attached["name"]} has pads {", ".join(pads)} that {ref} lacks',
                )
            )
        else:
            nets = ' and '.join(str(n) for n in record['pads'].values())
            checks.append(
                settle(dict(check, note=f'{attached["name"]} attached at {ref} ({nets}).'), [graph.claim(ref)])
            )
    checks = checks or [dict(what='option', status='pass', note=f'{_describe(item).capitalize()}.')]
    return row(
        graph,
        item['id'],
        checks,
        option=item['name'],
        configuration=_describe(item),
        forbidden=item['forbidden'],
        source=item.get('source'),
    )


def _state(graph, item, ref):
    """Whether a condition holds in an option: a jumper closed, or a part attached at a land or pair."""
    if any(a['ref'] == ref for a in item['attach']):
        return True
    device = graph.device(ref)[1]
    if getattr(device, 'kind', None) != 'jumper':
        return False
    return ref in item['closed'] or (ref not in item['open'] and device.props['default'] == 'closed')


def _exclusive(graph, item, declared):
    named, options = item['exclusive'], {DEFAULT: declaration(DEFAULT), **declared}
    met = {name: [c for c in named if _state(graph, option, c)] for name, option in options.items()}
    wrong = [name for name, held in met.items() if len(held) > 1 and not options[name].get('forbidden')]
    check = dict(what='exclusive', refs=named, met={name: held for name, held in met.items() if len(held) > 1})
    if wrong:
        return row(
            graph,
            item['id'],
            [
                dict(
                    check,
                    status='fail',
                    reason='; '.join(
                        f'option {name} has {" and ".join(met[name])}, which exclude each other'
                        + (f' ({item["reason"]})' if item['reason'] else '')
                        for name in wrong
                    )
                    + ': declare it forbidden= or change it',
                )
            ],
            exclusive=named,
            source=item['source'],
        )
    held = [name for name in met if len(met[name]) > 1]
    return row(
        graph,
        item['id'],
        [
            dict(
                check,
                status='pass',
                note=f'No option that is not forbidden has two of {", ".join(named)}'
                + (f'; forbidden: {", ".join(held)}.' if held else '.'),
            )
        ],
        exclusive=named,
        source=item['source'],
    )


# ---- Part 5: sweep: every combination of a small group of jumpers ----


def sweep(
    board: Board,
    jumpers: Sequence[str],
    *,
    attach: Mapping[str | tuple[str, str], Mapping[str, Fittable | None]] | None = None,
    rows: Collection[str] | None = None,
    variant: str | None = None,
    limit: int = 64,
) -> list[Report]:
    """Every combination of the jumpers (each closed or open) and of the parts that may be attached ({land or pair:
    {label: part or None}}) evaluated as an option of the board, declared or not: [{combination, declared (option
    name or ''), forbidden (reason, or the exclusion it breaks, or ''), status, rows}] with rows the figures and
    statuses of the ids in `rows` (default: those that are not pass), in which declarations scoped to options count
    in every combination. At most `limit` combinations."""
    from pcbdc.circuit import in_option, netlists

    choices = {key: dict(labels) for key, labels in (attach or {}).items()}
    count = 2 ** len(jumpers) * max(1, len(list(itertools.product(*choices.values()))))
    if count > limit:
        raise DesignError(f'sweep of {count} combinations: more than limit={limit}')
    base, intent = netlists(board, variant=variant)[0], board.intent
    scoped_ids = [i['id'] for key in EVALUATORS if key != KEY for i in intent.get(key, ()) if i.get('options')]
    graph = Graph(base)
    exclusions = [i for i in intent.get(KEY, ()) if 'exclusive' in i]
    found = []
    for states in itertools.product(('open', 'closed'), repeat=len(jumpers)):
        for picks in itertools.product(*[list(labels.items()) for labels in choices.values()]):
            closed = [ref for ref, state in zip(jumpers, states) if state == 'closed']
            attached = {key: part for key, (_, part) in zip(choices, picks) if part is not None}
            item = declaration(
                f'sweep-{len(found) + 1}',
                closed=closed,
                open=[ref for ref in jumpers if ref not in closed],
                attach=attached,
            )
            said = ', '.join(closed) + ' closed' if closed else 'no jumper closed'
            said += ''.join(f'; {key}: {label}' for key, (label, _) in zip(choices, picks))
            result = [r for r in in_option(configure(base, item), intent, only=scoped_ids) if r['id'] != BASELINE]
            shown = [r for r in result if (r['id'] in rows if rows else r['status'] != 'pass')]
            match = next((name for name, option in base.options.items() if _same(graph, option, item, jumpers)), '')
            broken = [
                ' / '.join(e['exclusive'])
                for e in exclusions
                if sum(_state(graph, item, c) for c in e['exclusive']) > 1
            ]
            forbidden = (base.options[match].get('forbidden') if match else None) or (
                '; '.join(f'exclusive {b}' for b in broken)
            )
            found.append(
                dict(
                    combination=said,
                    declared=match,
                    forbidden=forbidden or '',
                    status=worst(shown) if shown else 'pass',
                    rows='; '.join(
                        f'{r["id"]}: {r["status"]}' + (f' ({figures(r)})' if figures(r) else '') for r in shown
                    ),
                )
            )
    return found


def _same(graph, option, item, jumpers):
    """Whether a declared option is a combination: it sets only the swept jumpers, as the combination does, and
    attaches the same parts at the same places."""
    closed = lambda it: {ref for ref in jumpers if _state(graph, it, ref)}
    parts = lambda it: sorted((a['ref'], a['name']) for a in it['attach'])
    return (
        set(option['closed'] + option['open']) <= set(jumpers)
        and not option['fit'] + option['unfit']
        and closed(option) == closed(item)
        and parts(option) == parts(item)
    )


# ---- Part 6: report sections ----


@report_section('options')
def _options(subject, rows):
    """Per build option: what it sets, whether it is forbidden, the worst status of its rows and those that do not pass."""
    named = [r for r in rows if r['evidence'].get('options')]
    if not named:
        return None
    names = list(dict.fromkeys(name for r in named for name in r['evidence']['options']))
    own = {r['evidence']['option']: r for r in rows if r['id'].endswith(f':option:{r["evidence"].get("option")}')}
    table = []
    for name in names:
        states = {r['id']: r['evidence']['options'][name]['status'] for r in named if name in r['evidence']['options']}
        mine = own.get(name)
        forbidden = mine and mine['evidence'].get('forbidden')
        table.append(
            dict(
                option=name,
                configuration=mine['evidence']['configuration'] if mine else _describe(declaration(name)),
                forbidden=forbidden or '',
                status=worst([dict(status=s) for s in states.values()]),
                not_passing=', '.join(f'`{id}`' for id, s in states.items() if s != 'pass' and id != BASELINE),
            )
        )
    return table


@report_section('option rows')
def _matrix(subject, rows):
    """Option by row: each row that is not the same in every option (or not asked in all), its status and figures there."""
    named = [r for r in rows if r['evidence'].get('options')]
    names = list(dict.fromkeys(name for r in named for name in r['evidence']['options']))
    forbidden = {name for r in named for name, o in r['evidence']['options'].items() if o.get('forbidden')}
    cell = lambda o: o['status'] + (f' ({o["figures"]})' if o['figures'] else '')
    differ = [
        r
        for r in named
        if len(r['evidence']['options']) < len(names) or len({cell(o) for o in r['evidence']['options'].values()}) > 1
    ]
    return [
        dict(
            row=f'`{r["id"]}`',
            **{
                name + (' (forbidden)' if name in forbidden else ''): cell(r['evidence']['options'][name])
                if name in r['evidence']['options']
                else '-'
                for name in names
            },
        )
        for r in differ
    ] or None
