# Internals

The following sections trace a board through compilation, layout and verification. Each section names
the functions involved and the tests that cover them. For the overall structure, see the
[architecture guide](architecture.md). The [file reference](formats.md) describes the data passed between
stages, and [extending pcbdc](extending.md) covers common changes.

## 1. Board definition

During `build()`, pcbdc checks each call as it constructs the `Board`. A malformed call raises
`pcbdc.board.DesignError` at the offending line.

`pcbdc.board.Board` (in `python/pcbdc/board.py`) holds plain Python state that the compiler reads as it is:

| Attribute | Holds | Filled by |
|---|---|---|
| `components`, `nets` | parts (`Component`) with pin bindings, nets (`Net`) | `part`, `net`, `add`, `integrate` |
| `physical` | outline extras, planes, overlaps, graphics, package geometry | `plane`, `geometry`, ... |
| `routing` | per-net routing policies (`net_policies`), fanouts, routing settings | `route_net`, `fanout`, ... |
| `intent` | requirements, permissions, finishing policy, links, the records of checked annotations | `requirement`, `link`, the annotation methods |
| `placement_intent` | authored relationships, ownership, groups, connectors, rails | `relate`, `owns`, `group`, `rail` |
| `assemblies` | population variants | `part(..., population=)` |

Four further files add to the board without being separate objects for the board author:

- `python/pcbdc/annotations.py`: `Annotations` is a mixin of `Board` that holds the checked annotations. Each
  records its parameters under `board.intent[key]` and declares a requirement through `Annotations._checked`,
  which calls `Board.requirement(id, cls, text, check=...)`. The `check` word names the checker that will decide
  it (`netlist`, `power-audit`, `pin-proximity`, `diff-pair`, ...). Part 2 derives the power forest from the
  power declarations (`derive`); Part 3 holds the compile-time verdicts (section 3 below).
- `python/pcbdc/components.py`: a `Definition` made with `@component` is a circuit with terminals and no
  coordinates; `Board.integrate` puts it on the board as an `Integration`, which prefixes references and inner
  nets with the instance name and records where the parts go. `findings` checks each integration's boundary;
  `summary` is what the compiler records.
- `python/pcbdc/functions.py`: a `Part` is a package with functions on its pins (`SPI`, `I2C`, `Supply`, ...);
  `Board.add` places one and returns an `Instance` whose ports `Board.connect` joins. The `Registry` behind
  `Board.functions` keeps them for the wiring check (`findings`) and its receipts (`collect`, `markdown`,
  `write`; `python -m pcbdc.functions BOARD`).
- `python/pcbdc/pin_plan.py`: `McuPins.assign` chooses which processor pad carries which signal from a
  pin-function table of the project (`mcu/<name>.py`) and binds the nets while the board is built. Its second
  half, `plan` and `apply`, works on a compiled design after placement (section 2, "Pin swaps").

The physical values (`Outline`, `Stackup`, `Fabrication`, `Plane`, `Exclusion`) are in
`python/pcbdc/physical.py`, which imports only the standard library so that `kicad_worker.py` can load it.
Circuit declarations (`board.circuit`, `board.expect`, `board.device`) are described in
[circuit/internals.md](circuit/internals.md).

Tests: `tests/test_components.py`, `tests/test_functions.py`, `tests/test_annotation_checks.py`,
`tests/test_power_annotations.py`, `tests/test_mcu_pin_plan.py`, `tests/test_project_format.py`.

## 2. Compiling: from a Board to a bundle

The compiler loads a board module from the active project and passes any build arguments to it.
It resolves integer geometry, net rules and placement constraints, then writes the design, netlist
results and layout findings to a [bundle directory](formats.md).

Two entry points in `python/pcbdc/compiler.py`: `compile_design(name)` returns the design dictionary and a report
in memory; `write_bundle(name, output)` does the same and writes the bundle. The compilation itself is the list
`passes()`: one function per row, each taking the shared `Compilation` (the board, the design dictionary as it
grows, the intent and the lookup tables). Every pass's docstring says what it reads and what it adds.

| Passes, in order | What they do |
|---|---|
| `load_board`, `reject_unsupported`, `close_outline`, `index_board`, `record_settings` | run `build()` in the project; refuse authored features the engine cannot realise; sort parts and nets |
| `read_footprints`, `compile_nets`, `collect_models`, `compile_components`, `check_pad_options`, `check_net_ties`, `settle_anchored_poses`, `bind_support` | parse every `.kicad_mod` once; nets with widths and layers; components, pads, placement domains; net ties on net-tie footprints; datasheet needs paired with providers as pin proximities ([circuit/datasheets.md](circuit/datasheets.md)) |
| `list_planes`, `compile_rules`, `compile_planes`, `compile_exclusions`, `check_layout` | rules in nanometres, planes, keep-outs (declared, and the rule areas inside footprints, anchored to their part); cell areas and pin escape room checked before placement |
| `freeze_inputs`, `gather_intent`, `classify_nets`, `prefer_layers`, `price_plane_areas`, `state_requirements` | the intent record and the netlist verdicts (section 3); routing roles, pairs, layer costs; explicit-copper requirements |
| `group_components`, `compile_interfaces`, `finish_design`, `set_trunk_minimums`, `set_branch_currents` | functional groups, buses, the JSON records; minimum widths of power nets per layer and per branch |
| `add_typed_intent`, `write_report` | relationships, ownership, groups, power trees; `semantic_hash`; the report |

`add_typed_intent` calls `pcbdc.intent.derive`, which is itself a step table (`pcbdc.intent.steps`): index the
connectivity, read roles, find supply nets and shunts, add authored and frozen rows, then the default rules
(ownership, decoupling, protection, support, power paths), form groups and write the report. Precedence is
authored, then frozen, then default; every row carries its provenance; an ambiguous case is a diagnostic, never a
guess. Default rules never read reference designators, values or footprint names. `pcbdc.intent.cells` and
`pcbdc.intent.escape_rooms` are the layout checks `check_layout` runs.

`write_bundle` then encodes `design.json` as `design.pcir` with `flatc` (schema `schema/physical.fbs`), puts the
footprints and models in place from a content-addressed store (`intern_bytes`, `publish_asset`), writes
`inventory.json`, `intent-report.json`, a pin map for boards with processor pin plans, and `bundle.json` last.
`transform=` lets a caller rewrite the design before it is written; it must keep the design consistent and
recompute `semantic_hash`.

**Pin swaps.** Once parts are placed, `pcbdc.pin_plan.plan(data, pad_xy)` moves each processor signal to the legal
pad nearest to the parts it connects to and permutes declared swap groups; `pcbdc.pin_plan.apply(data, moves)`
writes the result into the design (only when the board permits `pin_swaps`) and refreshes the rows that depend on
pads (`refresh_contracts`, `pcbdc.circuit.refresh`). A hardware project passes it to `write_bundle` as
`transform=`.

The compiled output is pinned: `tests/test_golden_compile.py` compiles every fixture board under `tests/project`
and compares hashes with `tests/golden_compile.json`. A change that is meant to alter compiled output says so in
its commit and regenerates the file; any other change leaves it untouched. Further tests:
`tests/test_layout_profile.py`, `tests/test_pin_plan.py`, `tests/test_trunk_minimum.py`,
`tests/test_branch_currents.py`.

## 3. Checks that need no layout

During `gather_intent`, the compiler checks requirements marked `netlist` against the `Board` and
the derived power forest. It records rows `{id, status, reason, evidence}` in `intent['annotation_findings']`.

`pcbdc.annotations.findings(board, tree)` collects, in this order:

1. `pcbdc.functions.findings`: each function completely wired, mated ports meeting signal for signal, implied
   circuitry (pull-ups, decoupling, declared pairs) present. Ids `function:...` and `part:...`.
2. `pcbdc.components.findings`: the boundary of each integrated component. Ids `component:...`.
3. `pcbdc.circuit.findings`: the circuit intent rows, `circuit:...`; see
   [circuit/internals.md](circuit/internals.md).
4. The annotations in `NETLIST_CHECKS` (`capacity_margins`, `pulled`, `limit_resistors`, `rated_pins`,
   `dissipation`), each decided from the netlist and the power forest by its verdict function in Part 3 of
   `annotations.py`.

A status is `pass`, `fail` or `unverified` (the facts needed are missing, for example no power tree). Nothing here
looks at copper. The rows are copied into the KiCad check later by id (section 5), so a compile-time verdict
blocks a routed result exactly as a measured one does; diagram 5 in [formats.md](formats.md) shows the whole
path.

Two reports go beside the rows: `erc_report` (compiler Part 6, an electrical rule summary in the compile report)
and the layout findings of `check_layout` (`intent.cells`, `intent.escape_rooms`), which do not stop compilation
because the placer handles each case and reports it again under the same name.

Tests: `tests/test_annotation_checks.py`, `tests/test_functions.py`, `tests/test_circuit_*.py`.

## 4. The engine

The engine opens the bundle and computes component positions, pad escapes, route plans and copper
within each call’s budget. It returns JSON reports and candidate states that can be saved as `.pcst`
files or exported.

![Placement and routing stages](diagrams/engine-stages.svg)

`python/pcbdc/engine.py` is the only Python file that loads the native library:

- `Database(bundle)` opens a compiled bundle read-only; `Database.candidate()` makes a `Candidate`, one board state.
  `Candidate.fork()` is cheap (copy-on-write); `Candidate.save(path)` writes a `.pcst` and
  `Database.candidate(path)` reads it back.
- Each `Candidate` method runs one exported function of `native/api.h` and returns its report as a dict:
  `place`, `place_joint`; `package_access_realize` and the package calls; `global_plan`; `route`;
  `protect_checked_connectivity`, `repair_links`, `local_repair`, `cleanup_copper`, `polish_copper`; queries such as
  `connectivity`, `copper`, `poses`, `plane_islands`. Budgets are arguments (`seconds`, expansion limits); running
  out is not an error and the report names the reason.
- `pcbdc.engine.options` holds named engine settings that are not arguments of a call (placement cells, via sizes
  per net, a stage's layer, tuning values). `set`, `scoped`, `snapshot`, `restore`; names are checked against the
  library's own table (`native/options.hpp`).
- `open_database`, `fork_candidate` and `DatabasePool` keep databases open across trials in a worker process.
- Parts 5 to 7 are the C side: `ctypes` structures (`RouteOptions`, `GlobalOptions`, ...), `library()` which finds
  and loads the built library, and the function table `FUNCTIONS` (every function is required).
- Errors: `NativeError`, and `UnsupportedError` for a message starting with `unsupported: `.

The C++ side is described in [native/README.md](../native/README.md): the data model, how the build is arranged,
the C interface conventions and a reading order for the large files. Its five stages, as the diagram shows:

1. **Placement** (`placement.cpp`, `clusters.hpp`, `joint.hpp`; `PlacementEngine::run`, `run_joint`): a legal pose
   for every part inside its domain; cells are placed as one body.
2. **Package access** (`package_access.hpp`, `packages.hpp`; `package_access::realize`): for every pad a checked
   way out of its package (an existing path, a laid escape or a plane tap). Needs a repair contract for the exact
   state it works on.
3. **Global plan** (`global.cpp` `GlobalPlanner`, or the coordinated planner in `coordinated.hpp`): where each
   connection runs, as guides, plane taps and exact allocations. Advice for the router, not copper.
4. **Detailed routing** (`router.cpp`, `Evaluator::run`): tracks and vias that satisfy the clearance rules exactly;
   guided by the plan when there is one.
5. **Repair, cleanup, polish** (`Evaluator::coupled_repair`, `local_repair.hpp`, `cleanup.hpp`, `polish.hpp`):
   transactions that rip up and reroute a few nets, removal of dangling copper, straightening, widening and
   stitching. Each keeps its result only if it is better and verified. The final cleanup runs before polish and
   again after it (`stages.polish_and_clean`), because polish can leave stubs.

Every operation that can fail works on a copy of the candidate and assigns it back only on success; "rolled
back" in a report means the copy was dropped. The engine never claims a board is complete; that is section 5.

Tests: `tests/test_native.py` (needs the built library), `tests/test_engine_options.py`,
`tests/test_negotiated_rounds.py`, `tests/test_plane_access.py`, `tests/test_route_priority.py`.

## 5. Export and the independent KiCad check

KiCad checks the exported candidate for design rule violations and missing connections. The report
in `<stem>.check.json` includes the status of each declared requirement.

Export, `pcbdc.check.export_kicad(candidate, output)`:

1. Publish the bundle's footprints and models next to the output.
2. Write a request (`<stem>.request.json`) with the bundle, the poses and the copper, and hand it to
   `kicad_worker.py` under KiCad's own Python. `export_board` builds the board (footprints, pads bound to nets,
   copper, planes, keep-outs, edge), saves it, loads it again and reports the pad positions.
3. Compare the saved pads with the engine's (`pad_mismatches`); a mismatch raises after `<stem>.export.json` is
   written. The project file, library table and rules (`<stem>.rules.json`, with the physical digest) are
   written beside the board.

Check, `pcbdc.check.check_kicad(board)` (the work is in `_check_kicad`):

1. `_run_drc`: `kicad-cli` design rule check, which also refills the zones; `<stem>.drc.json`.
2. `_inspect_checked_board`: `kicad_worker.inspect_board` on the saved board reads what KiCad connects, the
   zones, the assembly sides, and runs the audits (section 6).
3. `audit_planes` and `_require_exported_state`: the checked board is the one that was exported.
4. Status: `checked-routing-complete` when there are no DRC errors, no missing connections and no finding of the
   independent copper audit; otherwise `checked-incomplete`.
5. `requirement_verdicts`: one row per declared requirement, its status taken from the decider its `check` names:
   `annotation_findings` for `netlist`, the inspection for the measured kinds (`COPPER_CHECKS`, `power-audit`,
   `pin-proximity`, `relative-placement`, `explicit-copper-net`), the check status for `routing-complete`. A
   requirement nothing can check stays `unverified`; a hard one becomes `unsupported`. Then
   `blocking_requirements` is every row with `cls == 'hard'` and a status other than `pass`.

The rest of `check.py` turns a check into decisions. `compare_connectivity` sets the engine's claimed
connectivity against KiCad's (`partition_index`, `fill_dependent_nets`); `physical_acceptance` accepts only DRC
errors that are declared courtyard overlaps; `plane_feedback` turns plane islands into repair requests; `seal` and
`reuse` bind a check to the exact files and checker so an unchanged state is not checked twice; Part 7 judges a
campaign of cases as a whole. `KicadWorker` keeps one `kicad_worker.py --serve` process per job;
`PCBDC_KICAD_PYTHON` and `PCBDC_KICAD_PRIORITY` choose the interpreter and how much of the machine KiCad may use.

Native results alone never count: a candidate the engine calls complete is accepted only through this check.

Tests: `tests/test_checker_slots.py`, `tests/test_review_performance.py`, `tests/test_courtyard_contact.py`; most
need KiCad.

## 6. Audits on the saved board

The audits compare the saved board, read through `pcbnew`, with the compiled design. The results feed
into `requirement_verdicts` through the inspection report.

`python/pcbdc/power_audit.py` and `python/pcbdc/audits.py` are imported by bare name by `kicad_worker.py`, so at
module level they import only the standard library (and `physical.py`, which does too).

- `power_audit.py`: resistances of tracks, necks and vias; `audit_power`: the declared power tree as currents
  (`physical.mode_flows`), the saved copper as a resistor graph (Part 3), and from them upper bounds on the
  voltage drop to every load and the IPC-2221 rating (`physical.ipc2221_current`) of every track, via and neck.
- `audits.py`: `route_quality` (length, detour, necks and passages of power nets; Part 5), `audit_power_widths`, `audit_power_width_currents`, `audit_diff_pairs`, `audit_net_classes` (length, area, vias, layers and distances of classified critical nets), `audit_signal_paths` (a signal end to end
  through its series parts, with its stubs), `audit_plane_paths` (the vias a pad reaches its plane through, on the
  contacts and fills of `plane_copper` in the worker), `audit_sense_taps` (whether a sense pin joins its net only at the pad
  named), `audit_net_keepouts` (copper of chosen nets in the regions of `net_regions`), `open_vias_in_paste` (via holes
  against `paste_apertures`), `audit_reference_continuity`,
  `audit_impedances`: width share of power nets, skew and coupling of pairs, length without a reference plane, and
  the share of a net whose saved width (and pair spacing) over the planes found under it (`planes_at`, beside
  `reference_cover` in the worker) gives the declared impedance, by the closed forms of `transmission.py`;
- advisory ledgers that never block: `build_ledger` (what is known about reaching each pad) and `advise`
  (open connections on pins that could be swapped).

`kicad_worker.py` itself adds the audits that need `pcbnew` objects: `audit_copper` (the independent copper rule
check), `audit_explicit_copper`, `audit_pin_proximity`, `audit_relative_placement`.

Tests: `tests/test_copper_audits.py`, `tests/test_ampacity_necks.py`, `tests/test_neck_minimum.py`,
`tests/test_power_trunk.py`.

## 7. Artifacts and views

`python/pcbdc/artifacts.py` decides what a run keeps and how its inputs are named. Identities are SHA-256
(`digest`, `file_digest`, `candidate_binding`, `machine_profile`). The artifact level, from `PCBDC_ARTIFACTS`
(`lean`, `stages`, `planner`, `all`), decides how much a routing run writes; `dumps` and `load_check` write and
read compact check rows; `link_identical` and `publish_copy` store identical files once; `should_prune` and
`prune_seed` reduce a finished seed to its result.

`python/pcbdc/views.py` draws PNG pictures from the engine's state, not from KiCad: `render` (all layers, pads
coloured by module), `render_iteration` (one picture per layer plus unresolved and access views),
`render_global`, `render_coordinated` and `render_channels` for the planners. Each picture says in its header
which state it shows. It is the only module of the results layer that needs Pillow.

Tests: `tests/test_artifacts.py`, `tests/test_planner_publication.py`.

## 8. Running a board: the stage recipe (`flow.py`, `lowering.py`, `stages.py`)

The user guide to a run is [flow.md](flow.md); this section is how it is built. Three files share the work:

| File | Holds | Depends on |
|---|---|---|
| `python/pcbdc/flow.py` | the order: the stage table, `Case`, recipes, the loops around the stages, the run report, `pcbdc run`, `pcbdc place`, `pcbdc recipes` | both below |
| `python/pcbdc/lowering.py` | what a run derives from a compiled design (engine options, halos, cell slots, pairs, links) and the routines that lay copper on a candidate (`lay_declared_links`, `lay_critical_nets`, `fanout_trial`), plus the two bundle passes | `stages.py` |
| `python/pcbdc/stages.py` | the reviewable steps: check a state (`review_iteration`), routing transactions (`guided_iteration`, `checked_links_iteration`), recording a stage (`record_stage`), `MetricCollector`, the case report helpers (`summary_lines`, `case_timing`), replay capture (`package_campaign`), and `run_case` behind `pcbdc finish` | `engine`, `check`, `views` |

**The stage table.** `pcbdc.flow.stages` returns `(stage, applies)` pairs in order; `run_case` runs each stage
whose `applies(case)` is true and nothing else. Every stage is a function of one `Case` and its docstring starts
with what it needs ("Needs the retained state.") and says what it leaves. The table, with the recipe options that
switch a stage, is in [flow.md](flow.md), "What a run does". `pcbdc.flow.stage_plan(recipe, design)` lists the
stages a recipe would run on a design, without running them.

**The Case** (`pcbdc.flow.Case`) is one pass of one (board, seed): its inputs (recipe, work budgets `policy`, the
run's copy of the native library, output and bundle directories, feedback round with its boosts and halos), the
fields derived from the design before the first stage (`derive`: split pairs, critical nets, declared links, plan
grid, declared fanouts), the fields the stages set (`db`, `candidate`, `placed`, `collector`), and two checked
rows: `row`, the latest, and `retained`, the accepted state the next routing step starts from. A stage that
routes opens a fresh candidate from `retained['checkpoint']`, runs one transaction, and keeps the result only when
its row is `accepted`. `Case.record` checks a state (the engine's exact connectivity between stages, KiCad when the
recipe says `kicad_check = "all"`); `Case.protect` holds a KiCad-checked state's connectivity as the contract
later repairs must keep.

**Recipes.** `pcbdc.flow.Recipe` is a frozen dataclass whose fields are the run options; each field is made by
`option(default, meaning, choices=, within=, flag=)`, so its type, default, meaning and bounds sit in one line.
`recipe_flags` generates the command-line flags from it and `recipe_overrides` reads them back; `RECIPES` holds
the built-in recipes as differences from the defaults; `project_recipes` reads `[recipe.NAME]` from
`pcbdc.toml`; `load_recipe(name, overrides)` resolves `extends`, applies the flags and checks types and bounds
(`make_recipe`, `Recipe.check`). `run_policy` turns the budget options into the stage budgets (`BUDGETS`) and
`engine_settings` into the run's engine options.

**The loops around the stages.**

```
run_boards                     copy the library (for a replay also the sources) to reproduction/, compile each board once (compile_boards)
  run_seed (one worker each)   per (board, seed), in a process pool of `workers`
    lowering.free_module_pass  place declared free modules, rebuild the board with them fixed
    lowering.pin_swap_pass     a first placement assigns pin swaps; bundles/<board>-swaps-s<seed>/
    run_case                   start_case, then the stage table; status, pruning, timing; case.json
    power_rounds / congestion_rounds
                               up to N more run_case passes with placement pulls or halos from the
                               checked result; keeps the best pass (power_rank, or fewest opens)
  summary_lines, report.json   the run report; replay.pdcr with --replay
```

A failure is contained at its level: a stage that raises ends its pass (`status = 'operation-failed'` and
`error`), a failed module pass fails its seed, and the run goes on with the other cases.

**How a case report is assembled.** `start_case` writes the first fields (board, seed, round, bundle, power vias,
halos, layout profile, `status = 'in-progress'`, an empty `iterations`). Each stage appends its checked rows to
`iterations` and adds its own keys (`placement`, `placement_trials`, `fanout_trial`, `cell_slots_off`,
`stage_failures`, ...). `publish` sets `retained`, `opens` and `status` (`checked-complete` or `checked-partial`).
`run_case` then prunes the seed's files at the `lean` level (`artifact_pruning`) and adds `steering_metrics`,
`case_wall_s` and `timing` (`pcbdc.stages.case_timing`) before saving `case.json`; `run_seed` adds the module
report, `feedback_rounds`, `pin_assignment_s` and `campaign_case_s`. `run_boards` collects the cases into
`report.json` with the run's recipe, options, sources, machine, budgets, compilation reports, `failures` and
`summary_lines`. What lands on disk is in [formats.md](formats.md), "The run directory".

**Placement only.** `pcbdc.flow.place_boards` runs the bundle placement with the same recipe settings and reports
each declared pin distance against its limit (`pin_distances`, `placement_table`).

Tests: `tests/test_flow.py` (lowering, recipes and flags, the stage plan, summary lines and timing),
`tests/test_artifacts.py`, `tests/test_replay.py`.

## 9. The optional groups

- `python/pcbdc/search/` runs many attempts within a budget and keeps only checked results. A project supplies
  `propose` and an evaluator script; `Search` owns budgets, the beam and deletion. The score of a checked state is
  `pcbdc.search.search.checked_metrics`: unmet hard requirements, partition gap, opens. Read
  `python/pcbdc/search/__init__.py` first.
- `python/pcbdc/bridge/` is a file-based job queue for running jobs where the engine and KiCad are; user guide
  [bridge.md](bridge.md).
- `python/pcbdc/jlc.py` is the JLCPCB parts index and cost; user guide [parts-and-cost.md](parts-and-cost.md).
- `python/pcbdc/sim/` runs the analyses a board declares (`board.circuit.transient`, `board.circuit.ac`) through
  ngspice; user guide [simulation.md](simulation.md).

### Simulator integration

The declarations are circuit data: `python/pcbdc/circuit/analyses.py` stores each expectation under
`intent['circuit_analyses']` and registers the evaluator for that key, which every evaluation of a board runs (the
compiler's, `pcbdc circuit`, pin swaps). The evaluator knows no simulator. It computes a key of everything the result
depends on that the board states (`analyses.content_key`: the declaration without its source line, the netlist and
every device with its model) and returns the verdict stored under that key, or an unverified row that says to run
`pcbdc sim`. Only inside `analyses.simulating()` does it call a simulator, which `pcbdc.sim.spice` registers with
`@simulator('spice')` in `pcbdc.circuit.spec.SIMULATORS`; the fresh rows are stored for the next evaluation. So the
core never imports `pcbdc.sim`, compiling never starts a process, and `pcbdc sim` evaluates exactly the netlists
(variants, build options) that the compiler evaluates.

Inside `pcbdc.sim.spice` one analysis goes through `STEPS`: a `Plan` (the parts the expectation nets reach without
passing a rail of the mode, SPICE names, the quantities with a spread, the gaps and claims), a deck per corner,
each run as declared and refined in a child process (`simulate`, cached by `cache_key`), `measure` per expectation
and corner, and `judge`: the worst corner, the numerics check (`settled`), then `graph.settle` with the model
claims, so an unreviewed model leaves a passing row unverified exactly as an unreviewed pad map does.

### The layout evaluation

`pcbdc sim BOARD --layout PATH` passes a `pcbdc.sim.extract.Layout` into `analyses.simulating(layout=)`. The
evaluator then returns only the fresh rows and stores none, and `spice.Analysis` builds an `extract.LayoutPlan`
instead of a `Plan`. `Plan` has the hooks for it, which on the netlist return their argument: `terminal(node, part,
pad)` (where a pad is written), `source_node` (where a rail or AC source attaches), `probes` (where an expectation
is measured), `_before_writing` and `_after_writing`. `LayoutPlan` decides which nets to lay out, maps every pad to
its node in the copper, and writes the branches of `extract.build_net` (R, L and C, or a `T` line with its series
R) as plan lines, so the deck stays one text that names the board's hash and the result cache needs no new key.
The copper comes from `kicad_worker.extract_copper` (request mode `extract`), cached by the board's hash; the
network is built in plain Python from that data with the power audit's resistance formulas and
`transmission.line_on`, and series runs are merged (`extract.reduce`). The run's opt-in stage
`flow.simulate_layout` calls `extract.evaluate_layout` on the compiled design and the seed's final board.

### From results to layout (`sim/feedback.py`)

`feedback.py` sits on top of the other two files and holds the command line (`main`). It measures (`measure`,
moved here with the other scalar arithmetic) and turns each measurement into a `Slack` (`slack_of`, stored by
`spice.judge` as `evidence.slack`). Everything else works on an *evaluator*: a function from a batch of
variations `{element key: value}` to the slack of each expectation. Two plan subclasses in `extract.py` give the
variations a deck: `ParasiticPlan` (the netlist with every pad on its own node, joined to its net by R and L, and
each net's C to the reference; also a 0 V source and a current-controlled source to measure the current into a
pin) and `ScaledLayoutPlan` (a `LayoutPlan` with chosen branches scaled). `Runner` runs a batch through the result
cache, the decks the cache lacks in one child process. On that: `sensitivities` (one rerun per element),
`bisect` (doubling, then halving), `budgets` (the steps of `BUDGET_STEPS`, then `translate` with `Facts` from the
board), `attribute` (per branch, its share, its dominant quantity, `action`), and `load_rows`. The run's round
stays in the run's layers: `flow.attribute_for_rounds` (inside the layout stage, the one place `flow` imports
`sim`) leaves plain data in the case report, `lowering.sim_boosts` turns it into `(pad, pad, factor)` boosts for
`place_joint`, exactly the channel `power_boosts` uses, and `flow.sim_rounds` runs and ranks the passes.
