# Architecture

pcbdc separates board design, layout and verification. Python defines the board and compiles it into
a bundle. The native engine uses that bundle to place and route components, then KiCad checks the export.

The [internals guide](internals.md) covers each stage in detail. The [glossary](glossary.md) defines
the terms used throughout the code.

## From board source to verdict

![From Python source to a checked KiCad board](diagrams/pipeline.svg)

1. The board module’s `build()` function returns a `pcbdc.board.Board`. Method calls define parts, nets,
   placement constraints, routing rules and the checker for each requirement.
2. `pcbdc.compiler.write_bundle` calls `build()`, loads the footprints and runs `pcbdc.compiler.passes`.
   These passes check netlist annotations, functions, components and circuits and record placement constraints.
3. The [bundle](formats.md) contains the design as JSON (`design.json`) and FlatBuffers (`design.pcir`,
   defined in `schema/physical.fbs`), along with footprints, models and reports. The compiler writes the
   hash manifest, `bundle.json`, last.
4. `pcbdc.engine.Database` opens the bundle read-only. The C++20 engine in `native/` works on copy-on-write
   board states called candidates. It places parts, plans pad escapes and routes, lays copper and repairs
   the layout. Each stage produces a JSON report.
5. `pcbdc.check.export_kicad` saves the candidate as a KiCad project, preserving placement and copper.
6. `pcbdc.check.check_kicad` determines whether the board passes. It runs KiCad’s design rule check,
   fills zones, reads connectivity through `pcbnew` and audits the saved copper.
7. `<stem>.check.json` records the overall status and the result of each requirement.
   `blocking_requirements` lists hard requirements that did not pass. `pcbdc.views` renders each stage.

If KiCad finds open connections, `pcbdc.engine.Candidate.protect_checked_connectivity` preserves the
groups already connected during subsequent repairs. Each repaired board goes through export and verification
again. The `stages()` function in `flow.py` uses the [recipe](flow.md) to determine the order and number of
attempts. See section 8 of the [internals guide](internals.md).

## Module dependencies

![Python modules and import rules](diagrams/layers.svg)

A file may import files of its own layer and of the layers below it, never above. The optional groups at the
side (`search/`, `bridge/`, `jlc.py`, `specs.py`, `handoff.py`, `sim/`) may import anything below them, and nothing in the layers needs them
(except the run stages that read the routed copper, listed below).
Keeping the direction one way is what lets the circuit checks run without the engine, the engine run without
KiCad, and `physical.py`, `transmission.py`, `audits.py` and `power_audit.py` load under KiCad's own Python.

A few imports go against this picture on purpose. All are inside functions, so they run late and cause no import
cycle at load time; `tests/test_layers.py` fails on any other, and holds the same table:

| File | Imports | Why |
|---|---|---|
| `board` | `intent` | Board.relate, Board.group: the kinds of relationship and group are defined in intent.py |
| `board` | `circuit` | Board.circuit, Board.circuit_report: the board's circuit Spec and report, on first use |
| `annotations` | `circuit` | findings: the circuit rows are part of the netlist verdicts |
| `components` | `circuit` | Integration.circuit: the circuit Spec inside a component definition |
| `pin_plan` | `circuit` | apply: the circuit rows are refreshed after pin swaps |
| `intent` | `engine` | relationship: the engine option passive_levers chooses default distances |
| `flow` | `sim` | simulate_layout, measure_support_paths: analyses and datasheet needs on the routed copper |

## The source files

Each Python file opens with a docstring that states its purpose and lists its parts. The layers, bottom to top:

**Base**

- `python/pcbdc/project.py`: a project is a directory with `pcbdc.toml`. The module finds its boards and assets,
  keeps `selections.json` (the purchasable part chosen for each component) and pcbdc's own build and cache
  directories, and provides content identities (SHA-256).
- `python/pcbdc/physical.py`: outline, stackup, fabrication limits, planes, keep-outs and per-layer width
  minimums, the IPC-2221 formulas and the currents of a declared power tree. Standard library only, because the
  power audit loads it under KiCad's own Python.
- `python/pcbdc/transmission.py`: impedance, effective permittivity and delay of microstrip, stripline and
  edge-coupled pairs from published closed forms, each with its validity range, and the width that gives a target
  impedance. Standard library only: the impedance audit loads it under KiCad's own Python.

**Authoring**: what a board file calls

- `python/pcbdc/board.py`: the `Board` class and its value types (`At`, `Near`, `InRegion`, `Hard`, `Soft`, ...):
  parts, nets, placement, routing policy, cells, links and requirements.
- `python/pcbdc/annotations.py`: checked annotations (`pulled`, `decouple`, `ampacity`, the power tree), the
  derived power forest, the netlist verdicts the compiler records (`findings`), and the trunk and branch widths
  derived from the power budget (`trunk_minimums`, `branch_currents`).
- `python/pcbdc/components.py`: reusable circuits, a general definition (`@component`) and its integration on one
  board (`Board.integrate`). See [components.md](components.md).
- `python/pcbdc/functions.py`: parts as packages with functions on pins (`SPI`, `I2C`, `Supply`, ...), the wiring
  check and its receipts. See [functions-and-parts.md](functions-and-parts.md).
- `python/pcbdc/pin_plan.py`: which processor pad carries which signal (`McuPins.assign`) and, after placement,
  which interchangeable pins trade places (`plan`, `apply`).

**Compile, and checks that need no layout**

- `python/pcbdc/compiler.py`: board to bundle: the pass table, a KiCad footprint reader, the asset store and the
  electrical rule report. See [internals.md](internals.md), section 2.
- `python/pcbdc/intent.py`: typed placement intent (ownership, decoupling, groups) with its provenance, and the
  layout checks that can be decided before placement.
- `python/pcbdc/circuit/`: circuit intent checks in pure Python: part facts with evidence, the netlist and the
  intent, compared on a conduction graph. See [circuit/README.md](circuit/README.md) and
  [circuit/internals.md](circuit/internals.md). Files:
  - `spec.py`, `kinds.py`, `devices.py`, `graph.py`: what a board author writes, the device kinds, the part
    fact (pad roles, properties, evidence) and the conduction graph the checks run on.
  - `contracts.py`, `modes.py`, `solve.py`, `options.py`, `clearance.py`: the checks (contracts), operating modes
    with their DC solution, board variants and build options, and part heights against clearance regions.
  - `support.py`: datasheet needs, checked on every board that fits the part.
  - `analyses.py`: transient and AC expectations as data; it knows no simulator.
  - `report.py`, `bringup.py`: the circuit report with its coverage inventory, and the first-power-on sheet
    (`pcbdc circuit BOARD --bringup DIR`), which arranges the report's rows per operating mode and judges
    nothing itself.
  - `system.py`: systems of several boards and the control maps traced through them.
  - `testing.py`: mutations and flips, for testing circuit declarations.
  - `__init__.py`, `__main__.py`: the public names and `python -m pcbdc.circuit`.
- `python/pcbdc/library.py`: part models with datasheet needs and review evidence. See [library.md](library.md).

**Engine**

- `python/pcbdc/engine.py`: the only Python file that talks to the native library: `Database`, `Candidate`, the
  engine options (`pcbdc.engine.options`) and the C function table.
- `native/`: the C++20 engine, one shared library from four translation units. See
  [native/README.md](../native/README.md) before changing it.
- `schema/`: FlatBuffers schemas: `physical.fbs` (the compiled design), `state.fbs` (a saved candidate),
  `global_cache.fbs` (the planning grid cache).

**Results**

- `python/pcbdc/check.py`: export to KiCad, the KiCad check, a status per requirement, native against checked
  connectivity, reuse of a check of the same state and campaign acceptance.
- `python/pcbdc/kicad_worker.py`: a script, not a module, that runs under KiCad's own Python (`pcbnew`). Request
  modes: `export` builds and saves the board, `inspect` reads a saved board, `extract` reads the copper of nets
  for the layout simulation, `rotate` turns a board, `panel-outline` computes a panel outline and `marks` adds
  pad-1 marks. `--serve` keeps one process for several requests.
- `python/pcbdc/power_audit.py`: currents and voltage drop on the declared power tree and the IPC-2221 ampacity of
  the saved power copper.
- `python/pcbdc/audits.py`: the measurements KiCad's DRC does not make: power widths, differential pairs,
  reference planes and the impedance of saved tracks, plus advisory ledgers.
- `python/pcbdc/artifacts.py`: content identities, the artifact level (`PCBDC_ARTIFACTS`), compact check rows,
  identical files stored once and pruning of a finished seed.
- `python/pcbdc/views.py`: PNG pictures of a candidate (placement, copper, guides, planner allocations) drawn from
  the engine's state, not from KiCad, and the layout pressure heat map.
- `python/pcbdc/pressure.py`: layout pressure of a placed or routed board as numbers: courtyard fill, pad density,
  routing demand and free area per grid cell, escape demand and blocked or wrong-side pads per package side,
  stretched local nets, and what stands in front of a pad (`Layout.corridor`).

**Running a board**

- `python/pcbdc/flow.py`: the run ([flow.md](flow.md)): recipes, the stage table, the run and placement commands.
- `python/pcbdc/lowering.py`: what a run gives the engine for a design (placement cells, via sizes, pairs, links)
  and the routines that lay links, critical nets and escapes on a candidate.
- `python/pcbdc/stages.py`: the building blocks of the stages (review an iteration, guided routing, access
  feedback, checked links, reference repair, `MetricCollector`, case reports) and `run_case` behind `pcbdc finish`.
- `python/pcbdc/diagnose.py`: explains a run from its records (`summary.md`, `pcbdc summary`): outcome, every open
  with its pads and blockers, the stage that left it, what stopped each stage, recurrence across seeds and the
  next actions, and the route-quality table (`pcbdc quality`).
- `python/pcbdc/replay.py`: self-contained, content-addressed replay packages. A run captures one and
  `pcbdc replay run` replays it. It imports nothing of the package.

**Manufacturing**

See [manufacturing.md](manufacturing.md) for commands and policies, and [formats.md](formats.md) for the files.

- `python/pcbdc/panel.py`: `pcbdc panel`: composes checked boards into a panel from a definition in the project's
  `panels/` (`Panel.board(name)` takes a board from `panels/boards.json` when no source is given): arrangement
  (`place`, `row`, `column`, `grid`), separation by channel or V-cut, frame, fill, tabs with mouse bites and
  quarter-turn rotation. KiCad generates the outline and checks the DRC; `pcbdc export` takes a built panel
  directory.
- `python/pcbdc/marks.py`: pad-1 marks: finds the orientation-sensitive parts and places a fenced silkscreen ring
  (or a bracket round pad 1) beside the marked pad, using pure geometry. `kicad_worker.add_pad1_marks` draws the
  result.
- `python/pcbdc/orient.py`: `pcbdc parts orient`: aligns the assembly house's footprint of each LCSC part (EasyEDA,
  cached) with the board's footprint and stores the rotation and origin offset in `orientations.json`; `pose`
  applies a record to a KiCad placement.
- `python/pcbdc/export.py`: `pcbdc export`: Gerber, drill, BOM and CPL files with a manifest, from a checked board
  and the selection database. The check must match the board and have no blocking requirement unless
  `--quote-only` is given; `--add-source-assignments` imports source-declared assignments.
- `python/pcbdc/jlc.py`: the JLCPCB parts index and assembly cost. See [parts-and-cost.md](parts-and-cost.md).
- `python/pcbdc/handoff.py`: the review pack of a routed board (board and project files, pin map, stored check, every
  verdict, critical nets, kicad-cli renders, part records, hashed manifest) and whether it is complete; `verify` judges any package from a clean
  copy.
- `python/pcbdc/pick.py`: `pcbdc parts pick`: parts by function and conditions, with assembly method and known footprint.
- `python/pcbdc/easyeda.py`: `pcbdc parts easyeda`: footprints converted from EasyEDA records, for personal use only.
- `python/pcbdc/specs.py`: part cards (`Board.part_spec`): the selected part of each card judged in the parts index
  (kind, package, ratings, an advisory price note), the receipt `pcbdc parts verify` writes and `pcbdc check` reads.
- `python/pcbdc/ffc.py`: a read-only audit of how a flat cable enters its connector footprint.
- `python/pcbdc/clean.py`: `pcbdc clean`: lists which run, panel and export directories are still in use (by a
  panel definition, a kept panel, a bridge job or the keep list in `pcbdc.toml`) and deletes the others with
  `--delete`, writing a log.

**Entry points**

- `python/pcbdc/cli.py` and `python/pcbdc/__main__.py`: the `pcbdc` command, one table of subcommands (`run`,
  `compile`, `route`, `replay`, `build`, `parts`, ...).
- `python/pcbdc/__init__.py`: the names a board file imports (`from pcbdc import Board, At, ...`).

**Optional groups**

- `python/pcbdc/search/`: many attempts within a budget of time and disk, keeping only checked results.
  `search.py` (`Search`), `parameters.py` (`ParameterOptimizer`: proposals that choose settings), `seeds.py`
  (`SeedSearch`: seeds per configuration), `workers.py` (`EvaluatorPool`: worker processes that stay alive).
- `python/pcbdc/bridge/`: a file-based job queue for running jobs on the machine that has the engine and KiCad.
  `bridge.py` (job records, worker and CLI), `policy.py` (queue access, job signatures and limits), `jobs.py` (progress reports and child
  jobs), `estimates.py` (duration estimates), `display.py` (the terminal monitor). See [bridge.md](bridge.md).
- `python/pcbdc/sim/`: simulation of the transient and AC analyses a board declares (`board.circuit.transient`,
  `board.circuit.ac`). Like KiCad for the board check, ngspice is an outside checker: pcbdc writes a deck, runs it
  in a child process with a time limit and turns its output into rows. Compiling and the engine never call it; the
  circuit package finds it through its registry (`@simulator`). `spice.py` writes, runs and judges the decks,
  `extract.py` builds the copper of a saved board as a network of R, L, C and transmission lines for the layout
  evaluation, and `feedback.py` turns results into budgets and proposals. See [simulation.md](simulation.md).

## Related guides

| To | Read |
|---|---|
| follow one stage in detail | [internals.md](internals.md) |
| look up a file format or report key | [formats.md](formats.md) |
| add something (an annotation, a pass, an engine option or function, a view) | [extending.md](extending.md) |
| change the C++ engine | [native/README.md](../native/README.md) |
| change the circuit checks | [circuit/agents.md](circuit/agents.md), [circuit/internals.md](circuit/internals.md) |
