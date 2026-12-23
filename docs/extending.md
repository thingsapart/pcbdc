# Extending pcbdc

Each extension below includes the relevant functions and tests. The [architecture guide](architecture.md)
describes the dependency layers, and [AGENTS.md](../AGENTS.md) lists the rules for changes.

Keep imports within the permitted layers and preserve compiled output unless the change explicitly targets it.
If a check cannot establish whether a requirement holds, report that uncertainty. A missing result cannot
count as a pass.

Run tests from the repository root.

```sh
PYTHONPATH=python python3 -m unittest tests.test_annotation_checks      # one module
PYTHONPATH=python python3 -m unittest discover -s tests                 # all; native and KiCad tests need both
```

## Add a checked annotation decided from the netlist

A checked annotation is a `Board` method that records a fact and declares a requirement; the compiler decides
it. Example: a requirement that a pin has a series resistor.

1. In `python/pcbdc/annotations.py`, Part 1, add a method to `Annotations` under the heading of its kind
   ("compile-time checks"). Validate the arguments and raise `DesignError` for a mistake (`self._pin(pin, name)`
   checks a `'REF.PIN'`). End with
   `return self._checked(KEY, id or f'...:{pin}', cls, text, 'netlist', **params)`: `KEY` is the list in
   `board.intent` that holds the declarations, `params` plain JSON values. Copy the shape of `pulled`.
2. In Part 3, write the verdict function `_name(item, f)` returning `(status, reason, evidence)`. `item` is one
   declaration as stored; `f` is `_Facts` (the board, `pad_net`, `members`, the power forest). Return
   `'unverified'` when the facts it needs are missing, never `'pass'`.
3. Add `(KEY, _name)` to `NETLIST_CHECKS`.
4. In `python/pcbdc/compiler.py`, `gather_intent`, add `KEY` to the tuple of keys that trigger
   `annotation_findings`, so a board that declares only this annotation gets its rows.
5. Nothing else: `pcbdc.check.requirement_verdicts` copies the row for `check='netlist'` by id, and a hard row
   that does not pass is blocking.
6. Document the method in its docstring and in the table at the top of `annotations.py`.

Tests: add cases to `tests/test_annotation_checks.py` (a passing board, a failing one, a missing fact that gives
`unverified`); run it and `tests.test_golden_compile` (boards that do not use the annotation compile unchanged).

Decided on the saved board instead: Use a new `check` word in step 1, skip steps 2 to 4, and:

1. Write the measurement in `python/pcbdc/audits.py` (`power_audit.py` for the power tree) if it needs only the copper and the design (it must import
   nothing outside the standard library at module level), or in `python/pcbdc/kicad_worker.py` if it needs
   `pcbnew` objects. Return one row per declaration with `id`, `status`, `scope` and the measured numbers.
2. Call it in `kicad_worker.inspect_board` and store the rows under a new key of the result.
3. In `python/pcbdc/check.py`, map the check word to that key in `COPPER_CHECKS`, or add a branch to
   `requirement_verdicts` when the row has another shape.

Tests: the audit function on hand-built segments in `tests/test_copper_audits.py`; the whole path needs KiCad.

## Add a compile pass

1. In `python/pcbdc/compiler.py`, Part 2, write `def name(ctx):` near the passes it belongs with. Its docstring
   says what it reads and what it adds ("Reads design['nets']; adds intent['x']"). A helper follows the pass that
   uses it.
2. Insert `name` in `passes()` at the point where everything it reads exists, with a one-line comment.
3. State the pass shares in a field of `Compilation`, with the pass that fills it in its comment.
4. A new key of the design dictionary also goes into `empty_design` (in write order), into `schema/physical.fbs`
   (`Design`, as an optional field so older bundles still load) and is read by the engine through the generated
   header. Keys inside `intent_json` need no schema change.
5. If the pass changes compiled output on purpose, regenerate the golden file with `PCBDC_UPDATE_GOLDEN=1` and
   say in the commit which fixture boards changed and why.

Tests: `tests.test_golden_compile` (must pass unchanged unless step 5 applies), plus a test of the pass on a
fixture under `tests/project`.

## Add a circuit contract or device kind

The circuit package has its own guide for this: [circuit/agents.md](circuit/agents.md), section "Recipes". In
short: a contract is a function `(graph, p) -> [checks]` decorated with `@contract(...)` in
`python/pcbdc/circuit/contracts.py`; a device kind is `@kind(...)` on its elements function plus a constructor in
`python/pcbdc/circuit/kinds.py`. Both exist on `board.expect` and in the reference tables at once.

Tests: a mutation case for every check (`tests/test_circuit_contracts.py`, `tests/test_circuit_families.py`), then
`PYTHONPATH=python python3 tests/test_circuit_docs.py --update` and `tests.test_circuit_docs`.

## Add a simulation expectation kind

An expectation kind is a declaration method and a measurement:

1. In `python/pcbdc/circuit/analyses.py`, add a method to `_TransientExpect` or `_ACExpect` that validates its
   parameters (`_time`, `_hz`, `_band`) and calls `self._declare(NAME, node, params, id, cls, reason)`. Parameters
   are plain JSON; the row id is `circuit:sim:<analysis>:<NAME>:<net>`.
2. In `python/pcbdc/sim/spice.py`, add `_NAME(p, scale, values) -> Measure(value, ok, slack, said)` to Part 6 and to
   `_MEASURES`. `slack` is the distance from the limit in the unit of `value` (negative outside): the numerics check
   compares the refined run's movement with it. Add its words to `_limit_words`.
3. Describe it in `docs/simulation.md` and in section 18 of `docs/circuit/reference.md`.

Tests: the measurement on a canned waveform or sweep in `tests/test_sim_spice.py` (class `Measurements`), and one
real deck in class `Real` that compares it with a closed form.

## Add a transmission-line model or a layout element

- A line model is a function in `python/pcbdc/transmission.py` returning a `Line` (z0, er_eff, low, high, model,
  accuracy): cite the source in the comment above it, state its range, return `outside(model, reason)` for
  anything beyond it, and make `low`/`high` cover the stated accuracy. Hook it into `cross_section` and `line_on`
  if it is a new kind of cross-section. Standard library only, Python 3.9 syntax (`tests/test_kicad_side.py`).
  Test it in `tests/test_impedance.py` against a published value, quoted in the test.
- A layout element (say a pad's own inductance) is a `Branch` in `python/pcbdc/sim/extract.py`: add it in
  `build_net` with `estimate=True` unless it comes from line parameters, name its origin in `what` and its KiCad
  ids in `sources`, and add what it still leaves out to `LIMITS`. If it needs more geometry, extend
  `kicad_worker.extract_copper` and raise `extract.FORMAT` so cached copper is read again. Test the network from
  canned geometry in `tests/test_sim_layout.py`; a routed check goes in its `Routed` class.

## Add an engine option

An engine option is a named text value read by the engine that is not an argument of a call.

1. In `native/options.hpp`, add a row `{"NAME", "kind", "one line of text"}` to `option_table`. The kind is
   `design`, `stage`, `tuning`, `experiment` or `trace` (see [native/README.md](../native/README.md), "Engine
   options").
2. Read it where it is needed with `pcbdc::option("NAME")` (`nullptr` when unset; an empty value is a value), and
   say in a comment there what the value means. Read it at the start of the call that uses it.
3. Python needs no change: the library lists its options (`pcbdc_options`) and `pcbdc.engine.options` checks
   names against that list. Set it with `engine.options.set(name=value)` or for one stage
   `with engine.options.scoped(name=value):`.
4. If the flow derives the value from the design, compute it in `python/pcbdc/lowering.py` and return it with the
   other options of that stage.

Tests: rebuild (`pcbdc build`), then `tests.test_engine_options` (its `test_native_registry` checks the library's
table) and the test of the behaviour the option switches.

## Add an exported engine function, end to end

1. Declare it in `native/api.h` with `PCBDC_EXPORT` and a comment that says what it does, what it returns and
   when it fails. Use the existing handle types (`pcbdc_candidate *`) and plain arrays with a length.
2. Define it in the `extern "C"` block at the end of the translation unit that has what it needs
   (`router.cpp` for routing, `global.cpp` for planning, `placement.cpp`, `database.cpp`). Wrap the body in
   `guard`, check arguments with `require`, and return the JSON report through the thread-local `response`:
   `pcbdc_polish_copper` in `router.cpp` is a short model. Work on a copy of the candidate and assign it back only
   on success.
3. ABI. A new function needs nothing more. Changing a signature or a struct of `api.h` needs a new number in
   `pcbdc_abi_version` (`native/database.cpp`), in the `abi` field `CMakeLists.txt` writes to `build-info.json`, and
   in the check of `pcbdc.engine.library`.
4. Python table. In `python/pcbdc/engine.py`, Part 7, add `'pcbdc_name': (result, [argument types])` to
   `FUNCTIONS`. The library built from this repository must have every function of the table.
5. Python method. In Part 2 add a `Candidate` method that validates its arguments, takes `self._lock`, calls
   `self._alive()`, then returns `json.loads(checked(self.lib, self.lib.pcbdc_name(self._pointer, ...)))`.
   `Candidate.polish_copper` is the model.
6. Build with `pcbdc build`; the build is `-Werror`.

Tests: a case in `tests/test_native.py`, which needs the built library. Any change under `native/`
changes the build fingerprint, so saved copper from an older build is tested again before reuse.

## Add a diagnostic view

1. In `python/pcbdc/views.py`, add a function in the part it belongs to (board views, global guides, planner
   allocations, channels), or a new part at the end. Take the candidate and an output path or directory; draw
   from `scene(candidate)` or the supplied planner report, never from KiCad files.
2. Write the state shown into the picture's header, as the other views do, and return a dict with `render_s`
   and the PNG path or paths.
3. List the function in the module docstring (the example block and the "Parts" outline).
4. Call it from the stage that has the state to show; the artifact level (`pcbdc.artifacts.level`) decides
   whether a run writes it.

Tests: a render of a small fixture candidate in `tests/test_planner_publication.py` or `tests/test_native.py`
(both need the native library); Pillow is the only extra dependency.
