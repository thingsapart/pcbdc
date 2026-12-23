# Circuit intent checks: for AI coding agents and tool builders

This guide pairs the steps for extending `pcbdc.circuit` with the checks each change must preserve.
The [reference](reference.md) lists the available names, and the [internals guide](internals.md)
explains the design decisions behind the checks.

## Module layout

| Path | Contents |
|---|---|
| `python/pcbdc/circuit/__init__.py` | `netlists`, `evaluate` (option by option), `in_option`, `merge`, `findings`, `refresh`; imports every module of the package so plug-ins register |
| `spec.py` | the registries `KINDS`, `CONTRACTS`, `EVALUATORS`, `EXTENSIONS`, `REPORT_SECTIONS`, `BEHAVIOURS` and their decorators |
| `options.py` | build options and exclusions (`option`, `exclusive`), `configure`, `across`, `combine`, `sweep`, the `options` and `option rows` sections |
| `devices.py`, `kinds.py` | `Evidence`, `Device`, `claim`, `review`; conditions (`NOMINAL`), behaviour helpers (`beta`, `table`, `tempco`, `linear`, `behaviour`), `resolve`; the device kinds |
| `graph.py`, `solve.py` | the evaluation input, the conduction graph and its primitives, the DC solver |
| `spec.py` | `Spec` (`board.circuit`), `Local` (inside a component), `Expect` (`*.expect.NAME`) |
| `contracts.py` | contract families; `row`, `gaps`, `close` and the shared helpers |
| `modes.py`, `system.py`, `clearance.py`, `options.py` | modes, systems, control maps, height, substitution |
| `scenarios.py` | what outside equipment can do, and the voltage at every IC pin in every combination |
| `filters.py` | the resistors and capacitors at a pin, and how long they keep it from following an event |
| `support.py` | datasheet needs: `bypass`, `series`, `pull`, `declare` (from `Board.add` and `board.device`), the evaluator of `circuit_support`, `match`, `bind` (the compile pass `bind_support`) |
| `analyses.py` | transient and AC analyses, SPICE models as part facts, stored simulation verdicts; the simulator itself is `pcbdc.sim` (registered with `@simulator`), never imported here |
| `report.py`, `bringup.py`, `__main__.py`, `testing.py` | the report and its coverage inventory, the first-power-on sheet (`--bringup`), `python -m pcbdc.circuit`, mutations and `flips` |
| `tests/test_circuit_*.py`, `tests/project/designs/circuit_*_fixture.py` | tests and generic fixtures; `circuit_docs_fixture.py` holds the examples of `docs/circuit/`, `circuit_option_fixture.py` the build-option one |

Hooks outside the package: `Board.circuit`, `Board.expect`, `Board.device`, `Board.circuit_report`
(`board.py`); `Integration.circuit`, `expect`, `device` (`components.py`); `annotations.findings`,
`compiler.compile_design`, `pin_plan.apply`.

## Invariants

1. Three facts stay independent. The part (device roles by pad), the wiring (netlist) and the intent (declaration)
   are stated separately. A contract never reads a device's connections to learn the expected net, and an expected
   net is never derived from the part it is checked against. `meet` is the one place where a node is taken from the
   wiring, and only as a relation between roles.
2. Device data is never inferred. No role, polarity, MPN or limit is taken from a reference, value, footprint or
   name; the only defaults are the symmetric two-terminal kinds of `kinds.default_device`. Missing data is a gap
   with a remedy, never a guess.
3. Evidence is stated honestly. Values in a model come only from the document cited in `source`, `checked` lists
   only claims that were actually compared, and `reviewed` is set only by whoever did the comparison. An agent
   states its own review as "agent, awaiting human sign-off". A sibling's value is never copied into the fitted
   part's model, a claim is never marked checked to clear a row, and a class is never raised to make a report clean.
4. Extensions plug in by adding files. A new kind, contract, evaluator, `Spec` method or report section is code that
   registers itself through a decorator of `spec.py`. It lives in the module of its family or in a project module
   that the project imports. Nothing in the core names a plug-in's key.
5. Rows have one shape. Every result is `{id, status, reason, evidence}`, built with `contracts.row(graph, id, checks,
   **evidence)`. The status is `pass`, `fail` or `unverified`, and within a row `fail` outranks `unverified`, which
   outranks `pass`. Checks are built with `graph.settle` so that unverified claims travel with them.
6. Hard rows that are not `pass` block. A Hard row blocks acceptance whether it fails or is unverified. There is no
   `accepted=`, and unverified is never downgraded to pass. A failing check stays failing whatever the evidence.
7. A board without declarations compiles unchanged. `circuit_devices` and `circuit_netlist` are written only
   when a check is declared, and tests assert that `intent_json` and the semantic hash stay the same.

## Recipes

Add a contract: write a function `(graph, p) -> [checks]` in `contracts.py` under the banner of its family (a project
puts its own in a module of its own) and decorate it with `@contract(name, family=, params=dict(device=REF, ...),
subject=)`. The function checks the device kind first with `is_kind`, then roles with `graph.on_net` / `terminal`,
then paths with `conducts`, `blocks` and `resistance`. Missing properties are reported with `contracts.missing`,
`port_limit` and `judge`. Every check needs a mutation case (see the matrices in `tests/test_circuit_contracts.py`
and `test_circuit_families.py`) and a "passes when" row in `reference.md`, followed by the docs test's `--update`.

Add a device kind: `@kind(name, roles={role: word}, symmetric=)` on `(device, value) -> [(R | C | D | SW | PORT,
role a, role b, value, tags, control)]` in `kinds.py` (or a project module), plus a constructor listed in
`__all__` that returns a `Device`. The constructor takes `evidence=` and `height_mm=` and stores only what the
caller states (`devices.given`).

Add a datasheet need to a part: `Device.needing(bypass(...), series(...), pull(...))` in the part library of the
hardware project, each with `source=` (document, section) and the document's own `level`; follow the workflow of
[datasheets.md](datasheets.md) section 2. Never write a value the cited section does not give; a band you assume is
said in `source`. Add a need kind: a constructor in `support.py` (`_need`), its slot or shared rule in `_plan`, a row
in reference.md section 19 and a mutation in `tests/test_circuit_support.py`.

Add a `Spec` extension and its evaluator: `@extension(name)` on `(spec, *args, **kwargs)`; translate names with
`spec.ref`, `spec.pin`, `spec.net`, make rails with `spec.rail`, store with `spec.declare(KEY, id, cls, text,
**item)` (items must be plain JSON). Register `@evaluator(KEY)` on `(graph, items) -> [rows]`. Read `graph.netlists`,
nodes and parts rather than `graph.netlist`, and the extension also serves a system (`system.NAME`).

Add a behaviour helper: a constructor in `devices.py` (listed in `__all__`, re-exported by `pcbdc.circuit`) that
returns `_spec(name, depends, basis, source, valid, **params)` as plain JSON, and `@behaviour_helper(name)` on `(spec,
conditions) -> (low, nominal, high)`; raise `devices.Unknown` with the remedy where it has no value. `basis` says
how strong the data is ("datasheet table", "B-value estimate"); rows quote it. Conditions are open names: give a new
one a nominal in `devices.NOMINAL` only when a nominal exists; otherwise a mode has to state it. Never store a
callable: `behaviour(fn, depends=, at=)` samples one into a table. Add a test per helper against hand figures.

Evaluate in build options: nothing to do. `evaluate` configures the netlist per option (`options.configure`) and
evaluators see one netlist (`graph.netlist.option`); a declaration item with `options` is filtered before the
evaluator runs. A check that carries a `table` (a list of flat dicts) keeps it per option in `evidence['options']`.

Add a report section: `@report_section(name)` on `(subject, rows) -> JSON value or None`; a list of flat dicts is
rendered as a table. Coverage (`report.coverage`) is an inventory, not a row: a new area enters it without touching
the compiled design or `blocking`.

Add a mutation: a function returning `mutate(netlist) -> changed copy` (see `testing._mutation`); for a system use
`system._mutation`. Mutations change the evaluation input, never board sources.

Add a docs example: put the code between `# [name]` and `# [/name]` in `tests/project/designs/circuit_docs_fixture.py`
(or in `tests/test_circuit_docs.py`), show it in the docs after `<!-- example: name -->`; show its output after
`<!-- output: name -->` with a function in `OUTPUTS`. Shell blocks need `<!-- command: name -->`.

## Running the tests without native code or KiCad

The circuit package is pure Python; the tests need neither the native library nor KiCad:

```sh
PYTHONPATH=python python3 -m unittest discover -s tests -p 'test_circuit*.py'
```

The compile tests set `KICAD10_3DMODEL_DIR` to a temporary directory when it is unset and use the fixture
footprints. After adding a contract, kind or extension, regenerate the reference tables:

```sh
PYTHONPATH=python python3 tests/test_circuit_docs.py --update
```

## pcbdc or the hardware project

| Belongs in pcbdc | Belongs in the hardware project |
|---|---|
| contract families, device kinds, need kinds, solver, report, CLI, mutations | device models, evidence and datasheet needs of the parts it fits, with the datasheets on file |
| generic fixtures under `tests/project` (placeholder parts, no product names) | overlays for routed boards, system definitions, modes of its boards |
| fixes when a correct board cannot be stated (open a pcbdc change, not a work-around) | the report tool, retained routed designs, the report it publishes |

Never put a product's board names, part choices or reports into pcbdc, and never vendor pcbdc into a hardware project.
