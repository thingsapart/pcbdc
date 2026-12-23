# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a board author writes, and the registries behind it.

`board.circuit` is the board's Spec: the device models declared on the board, the rails its declarations name, and
one method per registered extension (`board.circuit.mode(...)`, `.clearance(...)`, `.option(...)`).
`board.expect.CONTRACT(...)` declares one registered contract and returns the id of its row. Inside a component
definition `c.circuit`, `c.expect` and `c.device` are the same through Local, with the definition's own names.

    board.device('Q1', nmos(g=1, s=2, d=3, evidence=EV_NFET))        # the part fact, where the library has none
    board.expect.open_drain_pulldown(device='Q1', control=n['EN_N'], output=n['LOAD_EN'], return_net=n['GND'])
    reset = board.circuit.mode('reset', reason='processor in reset')   # an extension: a method of board.circuit

Every name that can be written there comes from a registry in this file, filled by a decorator: a device kind
(`@kind`), a contract (`@contract`, its parameters described with REF, NET, PIN, VALUE, ...), the rows of one kind
of declaration (`@evaluator`), a method of board.circuit (`@extension`), a report section (`@report_section`), a
part behaviour (`@behaviour_helper`), an outside simulator that runs declared analyses (`@simulator`). The package registers its own kinds and contracts this way (kinds.py,
contracts.py), and a hardware project registers further ones from a module of its own in the same way: a name
registers once, and nothing in the package names a registered key.

    from pcbdc.circuit.spec import NET, REF, contract

    @contract('my_check', family='project', params=dict(device=REF, net=NET))
    def my_check(graph, p):                       # board.expect.my_check(device='U1', net=n['X']) exists at once
        return [graph.on_net(p.device, 'out', p.net)]

Parts
  1. Spec: board.circuit, board.expect, board.device
  2. Local and Expect: the same inside a component definition; scope.expect.CONTRACT(...)
  3. Registries and their decorators: kind, contract, evaluator, extension, behaviour_helper, report_section,
     simulator
  4. The parameters of a contract: REF, NET, PIN, VALUE, SUPPLY, RETURN, many, optional, one_of
  5. Shared by every declaration: the baseline row, the build options a declaration is asked in
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar

from pcbdc.board import DesignError, Net
from pcbdc.project import authored_at

if TYPE_CHECKING:
    from pcbdc.board import Board, Component, NetRef, PinRef, Report, RequirementClass
    from pcbdc.circuit.devices import Device
    from pcbdc.circuit.graph import Netlist
    from pcbdc.circuit.system import System
    from pcbdc.components import Integration

_F = TypeVar('_F', bound=Callable[..., Any])  # a registered function: each decorator returns it unchanged

# ---- Part 1: Spec: board.circuit, board.expect, board.device ----


class Spec:
    """board.circuit. devices: {ref: Device} declared on the board (before the part library's); rails: {net:
    supply | ground} that declarations name. board.circuit.NAME(...) is the extension registered as NAME."""

    instance: str | None = None  # Local: the component instance whose names are in use

    def __init__(self, board: Board) -> None:
        self.board = board
        self.devices: dict[str, Device] = {}
        self.rails: dict[str, str] = {}

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name not in EXTENSIONS:
            raise AttributeError(f'board.circuit has no method {name}')
        return partial(EXTENSIONS[name], self)

    @property
    def expect(self) -> Expect:
        return Expect(self)

    # Names as the declaring scope writes them -> board references, pins and net names. Local overrides them.
    def ref(self, name: object) -> str:
        """A part of the board, or REF.MEMBER for one member of an array."""
        name = str(name)
        if name not in self.board.components and name.rpartition('.')[0] not in self.board.components:
            raise DesignError(f'Circuit declaration names an unknown part: {name}')
        return name

    def pin(self, pin: object) -> PinRef:
        """'REF.ROLE' or 'REF.PAD' of a known part."""
        ref, dot, role = str(pin).rpartition('.')
        if not dot:
            raise DesignError(f'Circuit declaration needs REF.ROLE or REF.PAD, got {pin}')
        return f'{self.ref(ref)}.{role}'

    def net(self, net: NetRef) -> str:
        return self.board._net_name(net, 'Circuit declaration')

    def matching(self, predicate: Callable[[Component], bool]) -> list[str]:
        return [ref for ref, component in self.board.components.items() if predicate(component)]

    def device(self, refs: str | Iterable[str] | Callable[[Component], bool], device: Device) -> None:
        """Declare the device model of a part, of several, or of every part a predicate on Component accepts."""
        names = (
            self.matching(refs)
            if callable(refs)
            else [self.ref(r) for r in ([refs] if isinstance(refs, str) else refs)]
        )
        for ref in names:
            component = self.board.components.get(ref)
            if component is None or set(device.pads()) - {pin.number for pin in component.pin_map.values()}:
                raise DesignError(
                    f'Device for {ref}: needs a part of the board with the pads {", ".join(device.pads())}'
                )
            self.devices[ref] = device
            if device.needs:
                from pcbdc.circuit.support import declare  # here: support.py builds on this file

                declare(self, ref, device)

    def rail(self, net: str, kind: str) -> None:
        """A board net (by name) that a declaration names as supply or ground is a rail; named both ways, a ground."""
        self.rails[net] = 'ground' if 'ground' in (kind, self.rails.get(net)) else 'supply'

    def declare(self, key: str, id: str, cls: RequirementClass, text: str, **item: Any) -> str:
        """Store one declaration as {id, **item} under intent[key], the key of a registered evaluator, with its
        checked requirement (check='netlist'). The first one also registers the baseline row."""
        if not any(r['id'] == BASELINE for r in self.board.intent['requirements']):
            self.board.requirement(
                BASELINE,
                'unknown',
                'Device models reviewed for the parts fitted, as far as circuit checks rest on them',
                check='netlist',
            )
        self.board._checked(key, id, cls, text, 'netlist', **item)
        return id

    def contract(
        self,
        contract: Contract,
        args: Sequence[Any],
        params: Mapping[str, Any],
        *,
        id: str | None = None,
        cls: RequirementClass | None = None,
        reason: str = '',
        source: str | None = None,
        options: str | Iterable[str] | None = None,
    ) -> str:
        """Declare a registered contract: validate and translate its parameters by the schema, name the row
        circuit:<contract>:<subject> and store {id, contract, params, source}. Returns the id. options: the build
        options it is asked in (scope, below; default every option), named in the default id after an @."""
        names = list(contract.params)
        given = {**dict(zip(names, args)), **params}
        if len(args) > len(names) or set(params) - set(names) or len(given) < len(args) + len(params):
            raise DesignError(
                f'{contract.name} takes {", ".join(names)}; got {len(args)} positional and {sorted(params)}'
            )
        missing = [name for name, param in contract.params.items() if param.required and name not in given]
        if missing:
            raise DesignError(f'{contract.name} needs {", ".join(missing)}')
        values = {
            name: self._value(param, given[name], f'{contract.name} {name}') if name in given else param.default
            for name, param in contract.params.items()
            if name in given or not param.quiet
        }
        subject = '+'.join(
            str(v)
            for name in contract.subject
            for v in (values[name] if contract.params[name].many else [values[name]])
        )
        label, asked = contract.name.replace('_', ' '), scope(options)
        return self.declare(
            'circuit_contracts',
            id or asked.id(f'circuit:{contract.name.replace("_", "-")}:{subject}'),
            cls or contract.cls,
            f'{subject}: {label}' + (f': {reason}' if reason else '') + asked.text,
            contract=contract.name,
            params=values,
            source=source,
            **asked.item,
        )

    def _value(self, param, value, what):
        if param.many:
            return [self._one(param, v, what) for v in ([value] if isinstance(value, (str, Net)) else value)]
        return self._one(param, value, what)

    def _one(self, param, value, what):
        if value is None and not param.required:
            return None
        if param.kind == 'value':
            if param.choices and value not in param.choices:
                raise DesignError(f'{what} is one of {", ".join(map(str, param.choices))}, not {value!r}')
            return value
        name = getattr(self, param.kind)(value)
        if param.rail:
            self.rail(name, param.rail)
        return name

    @property
    def declared(self) -> bool:
        """Whether the board declares a circuit check: only then does it serialise devices and rails."""
        return declared(self.board.intent)

    def netlist(
        self,
        devices: Mapping[str, Device] | None = None,
        *,
        variant: str | None = None,
        dnp: Collection[str] = (),
        selections: Report | None = None,
        design: Report | str | Path | None = None,
    ) -> Netlist:
        """The evaluation input: the board's netlist with the declared devices and rails. devices: further ones.
        design: a compiled or routed design of the same board whose wiring replaces the source's
        (Netlist.with_wiring): for a board that adopted its declarations after it was compiled."""
        from pcbdc.circuit.graph import Netlist  # here: graph.py builds on the registries of this file

        netlist = Netlist.from_board(
            self.board, {**self.devices, **(devices or {})}, variant=variant, dnp=dnp, selections=selections
        )
        netlist.rails.update(
            {net: kind for net, kind in self.rails.items() if kind == 'ground' or net not in netlist.rails}
        )
        return netlist if design is None else netlist.with_wiring(design)

    def record(self) -> Report:
        """What the board adds to its intent when it declares a circuit check (Netlist.to_intent), else {}."""
        return self.netlist().to_intent() if self.declared else {}


# ---- Part 2: Local and Expect: the same inside a component definition; scope.expect.CONTRACT(...) ----


class Local(Spec):
    """The board's Spec inside a component definition (c.circuit, c.expect, c.device): parts by their local
    names, pins as PART.ROLE and nets as the definition names them (terminals and inner nets). What is declared
    lands on the board under board references, which carry the instance name."""

    def __init__(self, integration: Integration) -> None:
        root = integration.board.circuit
        self.integration, self.board, self.devices, self.rails = integration, root.board, root.devices, root.rails

    @property
    def instance(self) -> str:
        return self.integration.label

    def ref(self, name: object) -> str:
        try:
            return self.integration.ref(str(name))
        except DesignError:
            part, dot, member = str(name).rpartition('.')
            if not dot:
                raise
            return f'{self.integration.ref(part)}.{member}'

    def net(self, net: NetRef) -> str:
        found = net if isinstance(net, Net) else self.integration.terminals.get(net) or self.integration.inner.get(net)
        if found is None:
            raise DesignError(
                f'{self.integration.label}: circuit declaration names no connected terminal or inner net: {net}'
            )
        return found.name

    def matching(self, predicate: Callable[[Component], bool]) -> list[str]:
        return [ref for ref in self.integration.refs() if predicate(self.board.components[ref])]


class Expect:
    """scope.expect.CONTRACT(...) declares one registered contract in a scope (a Spec, a Local; a system brings
    its own): the contract's parameters in order or by name, then id=, cls= (default: the contract's, Hard),
    reason= and options= (the build options it is asked in). The scope's contract() translates the names and stores
    the declaration; the call returns its id."""

    def __init__(self, scope: Spec | System) -> None:
        self._scope = scope

    def __getattr__(self, name: str) -> Callable[..., str]:
        contract = CONTRACTS.get(name)
        if contract is None:
            raise AttributeError(f'No circuit contract {name}; registered: {", ".join(sorted(CONTRACTS))}')

        def declare(*args, id=None, cls=None, reason='', options=None, **params):
            return self._scope.contract(
                contract,
                args,
                params,
                id=id,
                cls=cls,
                reason=reason,
                options=options,
                source=authored_at(),
            )

        return declare


# ---- Part 3: registries and their decorators ----

KINDS: dict[str, Kind] = {}
CONTRACTS: dict[str, Contract] = {}
EVALUATORS: dict[str, Callable[..., list[Report]]] = {}  # (graph, items) -> rows
EXTENSIONS: dict[str, Callable[..., Any]] = {}  # (spec, *args, **kwargs) -> anything
REPORT_SECTIONS: dict[str, Callable[..., Any]] = {}  # (subject, rows) -> JSON value or None
BEHAVIOURS: dict[str, Callable[..., tuple[float, float, float]]] = {}  # (spec, conditions) -> (low, nominal, high)
SIMULATORS: dict[str, Callable[..., list[Report]]] = {}  # (graph, items) -> rows, run only when asked (analyses.py)


def _register(table, name, value):
    if name in table:
        raise DesignError(f'Circuit plug-in {name} is registered twice')
    table[name] = value


@dataclass(frozen=True)
class Kind:
    name: str
    roles: dict[str, str] | None  # {role: word for it in diagnostics}; None: each device names its own roles
    symmetric: bool | Callable[[Device], bool]  # exchanging the two terminals gives the same device
    elements: Callable[
        ..., list[tuple[Any, ...]]
    ]  # (device, part value) -> [(kind, role a, role b, value, tags, control)]


def kind(
    name: str, *, roles: Mapping[str, str] | None, symmetric: bool | Callable[[Device], bool] = False
) -> Callable[[_F], _F]:
    """Register a device kind by the function that gives its elements, in roles: `(device, value)` ->
    `[(R | C | D | SW | PORT, role a, role b, value, tags, control)]`. A D runs from a to b, a PORT has role b
    None, and the control of a SW names its controlling roles under 'plus' and 'minus'. The graph turns roles
    into pads and nodes."""

    def register(elements):
        _register(KINDS, name, Kind(name, roles, symmetric, elements))
        return elements

    return register


@dataclass(frozen=True)
class Contract:
    name: str
    family: str
    params: dict[str, Param]  # in the order positional arguments are taken
    check: Callable[..., list[Report]]  # (graph, p) -> [checks]; p: the declared parameters by name
    cls: str = 'hard'  # requirement class of a declaration that states none
    subject: tuple[str, ...] = ()  # the parameters whose values name the row: circuit:<contract>:<subject>


def contract(
    name: str,
    *,
    family: str,
    params: Mapping[str, Param],
    cls: RequirementClass = 'hard',
    subject: str | Sequence[str] | None = None,
) -> Callable[[_F], _F]:
    """Register a contract by its body `(graph, p) -> [checks]`; params: {name: Param}, the schema the
    declaration is validated and translated with. subject: the parameter (or parameters) that name the row in
    its id; default: the first. cls: the class of a declaration that gives none."""

    def register(check):
        named = (subject,) if isinstance(subject, str) else tuple(subject or list(params)[:1])
        _register(CONTRACTS, name, Contract(name, family, dict(params), check, cls, named))
        return check

    return register


def evaluator(key: str) -> Callable[[_F], _F]:
    """Register `(graph, items) -> rows` for the declarations a board keeps under intent[key]
    (circuit_contracts, circuit_modes, circuit_clearances). Rows are {id, status, reason, evidence}."""

    def register(evaluate):
        _register(EVALUATORS, key, evaluate)
        return evaluate

    return register


def declared(intent: Mapping[str, Any]) -> bool:
    """Whether an intent holds a declaration some registered evaluator has rows for."""
    return any(intent.get(key) for key in EVALUATORS)


def extension(name: str) -> Callable[[_F], _F]:
    """Register `(spec, *args, **kwargs)` as the method `name` of a board's circuit Spec (board.circuit.NAME;
    in a component definition c.circuit.NAME, where spec.ref, spec.pin and spec.net take local names). It names
    parts and nets through those three and stores what it declares with spec.declare(key, id, cls, text, **item)."""

    def register(method):
        _register(EXTENSIONS, name, method)
        return method

    return register


def behaviour_helper(name: str) -> Callable[[_F], _F]:
    """Register `(spec, conditions) -> (low, nominal, high)` as the behaviour `name` (devices.py): spec is the stored
    form {behaviour: name, depends, basis, source, valid, **params} that its constructor returns, conditions every
    condition with the nominals filled in; raise devices.Unknown where it has no value."""

    def register(helper):
        _register(BEHAVIOURS, name, helper)
        return helper

    return register


def simulator(name: str) -> Callable[[_F], _F]:
    """Register `(graph, items) -> rows` as the outside simulator `name` for declared analyses (analyses.py): it
    simulates the analyses of the items and returns one row per expectation. It runs only inside
    analyses.simulating(); compiling and checking read the verdicts it stored and never call it."""

    def register(run):
        _register(SIMULATORS, name, run)
        return run

    return register


def report_section(name: str) -> Callable[[_F], _F]:
    """Register `(subject, rows) -> JSON value or None` as the section `name` of the circuit report. It is called
    for each subject of a report (a Board, or a further row source such as a system) with that subject's rows;
    None leaves the subject out. The report keeps the values as {subject name: value}; in markdown a list of flat
    dicts becomes a table."""

    def register(section):
        _register(REPORT_SECTIONS, name, section)
        return section

    return register


# ---- Part 4: the parameters of a contract ----


@dataclass(frozen=True)
class Param:
    """One parameter of a contract. kind: ref (a part), net, pin (REF.ROLE or REF.PAD) or value (a literal)."""

    kind: str
    many: bool = False
    required: bool = True
    default: Any = None
    choices: tuple[Any, ...] = ()
    rail: str | None = None  # supply | ground: the net named here is a rail of the board
    # Left out of the stored parameters while not given (evaluation supplies the default), so a declaration made
    # before the parameter existed records the same row: for parameters added to a contract later.
    quiet: bool = False


REF, NET, PIN, VALUE = Param('ref'), Param('net'), Param('pin'), Param('value')
SUPPLY, RETURN = Param('net', rail='supply'), Param('net', rail='ground')


def many(param: Param) -> Param:
    """A sequence of such parameters (devices=, lines=, through=)."""
    return replace(param, many=True)


def optional(param: Param, default: Any = None, *, quiet: bool = False) -> Param:
    """A parameter that may be left out; quiet=True: not stored when left out (Param.quiet)."""
    return replace(param, required=False, default=default, quiet=quiet)


def one_of(*choices: Any) -> Param:
    return Param('value', choices=choices)


# ---- Part 5: shared by every declaration ----

BASELINE = 'circuit:part-evidence'  # the row that lists every gap in part data with the rows it affects


def scope(options: str | Iterable[str] | None) -> SimpleNamespace:
    """The build options a declaration is asked in (None: every option): id(default) names one option after an @
    (circuit:pull:Q1.g@ntc-a; with several, the id stays as it is: give each declaration its own id or name), text
    says so and item holds them as stored ({options: [...]}, or {})."""
    names = [options] if isinstance(options, str) else list(options or ())
    if options is not None and (not names or not all(isinstance(n, str) and n for n in names)):
        raise DesignError(f'options= names build options, not {options!r}')
    return SimpleNamespace(
        id=lambda id: f'{id}@{names[0]}' if len(names) == 1 else id,
        item=dict(options=names) if names else {},
        text=f' (options {", ".join(names)})' if names else '',
    )
