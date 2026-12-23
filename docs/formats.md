# Formats

Each entry lists the main fields in a file and the code that writes them. For tools that read or write
these files, the implementation defines the exact format.

## The bundle

`pcbdc.compiler.write_bundle(name, output)` (and `pcbdc compile`) writes one directory per compiled board:

| File | What it is | Written by |
|---|---|---|
| `design.json` | the design dictionary, canonical JSON (sorted keys, no spaces), all lengths in integer nanometres | `encode_design` |
| `design.pcir` | the same design as FlatBuffers (`schema/physical.fbs`, file identifier `PCIR`); the engine maps this file | `encode_design` via `flatc` |
| `inventory.json` | the compile report: toolchain identity, counts, layout findings, intent report, ERC, `semantic_hash`, `binary_sha256` | `write_report`, `write_bundle` |
| `intent-report.json` | the intent part of the report alone: every typed relationship with its provenance, diagnostics | `write_bundle` |
| footprints and models | at the paths `design.json` names under `assets`, linked from a content-addressed store (or copied with `shared_assets=False`) | `publish_assets` |
| `pin-map.csv`, `pin-map.json` | the processor pin assignment, for boards with pin plans; `Board.replay_pin_map` reads it back | `write_pin_map` |
| `bundle.json` | the manifest, written last: `major`, `design` (`design.pcir`), `sha256` of it, `json_sha256`, `semantic_hash`, and `assets` with `identity`, `path`, `sha256` | `write_manifest` |

A reader accepts a bundle only after verifying `bundle.json`. Every file is replaced atomically
(`pcbdc.compiler.atomic_write`), so a bundle is never seen half written.

### `design.json`

The top-level keys, in the order `pcbdc.compiler.empty_design` creates them:

| Key | Holds |
|---|---|
| `major`, `minor` | format version (minor becomes 3 once typed intent is added) |
| `name`, `semantic_hash` | the board name; SHA-256 of the canonical design, computed last |
| `required_capabilities` | engine features the design needs |
| `outline`, `cutouts`, `layers`, `rules` | board shape, copper layers with their roles, fabrication rules |
| `assets` | footprints and models: identity, path, sha256 |
| `components`, `pads`, `nets` | parts with poses and placement domains; pads with shape, layers, net; nets with widths, layers, roles |
| `exclusions`, `planes` | keep-out regions; copper planes with clearances and thermals |
| `functional_groups`, `interfaces`, `allowed_overlaps` | declared blocks, buses, courtyard overlaps allowed |
| `physical_json`, `intent_json`, `compatibility_json`, `provenance_json` | JSON text the engine passes through: the board's physical extras, its intent, what passed through compilation unchecked, where inputs came from |
| `relationships`, `ownership`, `placement_groups`, `power_trees` | typed placement intent from `pcbdc.intent.derive` and the power model |

`intent_json` is the board's `intent` dictionary with what the compiler adds. The keys a tool reads most:
`requirements` (every declared requirement, below), `annotation_findings` (the compile-time verdict rows),
`permissions`, `finishing`, `links`, `placement_guidance`, `trunk_minimums`, `branch_currents`, `functions`,
`components`, and the circuit keys `circuit_devices`, `circuit_netlist`, `circuit_contracts`, `circuit_modes`, ...
(present only when the board declares a circuit check).

## The IR schema (`schema/`)

| File | Root table | Identifier | What it describes |
|---|---|---|---|
| `schema/physical.fbs` | `Design` | `PCIR` | the compiled board: `Polygon`, `Domain` (where a part may go: fixed, region, near, segment, edge), `Asset`, `Layer`, `Net` (with `BranchPin` currents), `Plane`, `Pad`, `Fanout`, `Component`, `Overlap`, `FunctionalGroup`, `Interface`, `Relationship`, `Ownership`, `PlacementGroup`, `PowerTree` (`PowerNode`), `Exclusion`, `Rules`; structs `Point` and `Pose` in nanometres and microdegrees |
| `schema/state.fbs` | `CandidateState` | `PCST` | a saved candidate: `Copper` records, `EvaluationMeta` and `RouteContext` (how the copper was made), `RepairContract` (`CheckedGroup`), the package store (`PackagePlan`, `PackageProposal`, ...) and the access store (`AccessWitness`, `AccessOwned`) |
| `schema/global_cache.fbs` | `GlobalResources` | `PCGR` | the planning grid of one placement, cached on disk as `<key>.pcgr` |

The table and field names in `physical.fbs` follow the keys of `design.json` one to one: `flatc --strict-json`
encodes the JSON directly. A field added to one must be added to the other, and the engine reads it through the
generated header `physical_generated.h`.

## The saved candidate (`.pcst`)

`pcbdc.engine.Candidate.save(path)` (`pcbdc_save`) writes poses, copper, repair contract, package store and access
state as a `CandidateState`, replacing the file atomically. `Database.candidate(path)` (`pcbdc_restore`) reads it
for the same board and checks the digests; the global plan is not saved. Copper saved by another build of the
engine is kept but tested again before it is trusted (`native/README.md`, "Saving and restoring").

## The engine's JSON reports

Most engine calls return a JSON report, which `engine.py` turns into a dict. There is no single schema; the
common shape is:

- a `status` or `termination` naming how the call ended (`deadline`, `expansion-budget`, `cancelled`, ...): running
  out of budget is a result, not an error;
- the counts the call changed (placed parts, routed connections, opens, ripped nets) and its timing;
- digests that bind the report to a state (`physical_digest`, `pose_digest`, an evaluation key);
- a status such as `rolled-back` (polish, repair trials) when the call worked on a copy and dropped it.

`Candidate.report()` gives the whole state's report, with `routing.connectivity` the engine's own view of which
pads are joined. Treat it as a claim: only the KiCad check decides.

## The KiCad export and check

`pcbdc.check.export_kicad(candidate, '<dir>/<stem>.kicad_pcb')` and `pcbdc.check.check_kicad` write, per stem:

| File | Holds |
|---|---|
| `<stem>.kicad_pcb`, `<stem>.kicad_pro`, `fp-lib-table` | the exported board and project |
| `<stem>.request.json` | what the KiCad worker was asked to build: bundle, poses, copper |
| `<stem>.rules.json` | the binding of the export: the project and the physical digest of the candidate |
| `<stem>.export.json` | the export report, with the pad comparison |
| `<stem>.drc.json` | KiCad's own DRC report |
| `<stem>.check.json` | the check: below |
| `<stem>.connectivity.json` | in lean runs, the inspection that `check.json` then refers to instead of embedding it (`pcbdc.artifacts.load_check` reads both forms) |
| `<stem>.review-evidence.json` | for an accepted check, hashes of every file above and the checker environment (`pcbdc.check.seal`) |

`check.json` keys: `status` (`checked-routing-complete` or `checked-incomplete`), `missing_connection_records`,
`physical_errors`, `warnings`, `error_types`, `board_sha256`, `physical_digest`, `rules_verified`,
`planes_verified`, `independent_rule_findings`, `connectivity` (the inspection: `groups`, `planes`,
`assembly_sides`, `power`, `pin_proximity`, `diff_pairs`, `critical_nets`, `signal_paths`,
`plane_paths`, `sense_taps`, `net_keepouts`, `paste_vias`, ...), `requirements`, `blocking_requirements`, and
timings (`drc_s`, `inspection_s`).

## Requirement rows

![Requirement checks and acceptance criteria](diagrams/requirements.svg)

A requirement is declared in the board source as `{id, cls, text, check}` in `intent['requirements']`, by
`pcbdc.board.Board.requirement` or by a checked annotation through `Annotations._checked`:

- `id`: unique on the board (`routing-complete`, `source-capacity`, `circuit:pull:U2.en`, ...).
- `cls`: how binding it is: `hard`, `soft`, `conditional` or `unknown` (`pcbdc.board.Hard`, `Soft`,
  `Conditional`, `Unknown`).
- `check`: the checker that decides it: `netlist` (compile time), or one measured on the saved board:
  `power-audit`, `power-width`, `power-width-current`, `diff-pair`, `plane-reference`, `pin-proximity`,
  `relative-placement`, `explicit-copper-net`; `impedance` is both (its compile-time row in
  `annotation_findings`, its saved-board row from the worker's `impedances` list: `{in_window_fraction, layers:
  {layer: {total_nm, inside_nm, outside_nm, unverified_nm}}, worst, window_ohm}`). Rows a run adds with
  `--layout-sim` carry `layout-sim`. `None` leaves it to a person.

`pcbdc.check.requirement_verdicts` makes one row per requirement: the declaration plus `status` (`pass`, `fail`,
`unverified`, or `unsupported` for a hard requirement no checker can decide), `reason`, and where available
`evidence`. Then

```
blocking_requirements = [row for row in requirements if row['cls'] == 'hard' and row['status'] != 'pass']
```

so an unverified or unsupported hard requirement blocks exactly as a failed one. The check `status` is separate:
it says whether the copper is legal and connected, and a board can be `checked-routing-complete` with blocking
requirements. A search counts the blocking rows first in its score (`pcbdc.search.search.checked_metrics`).

## Other reports

- `<board>-receipts.md` and `.json`: the function check, `pcbdc receipts BOARD -o DIR`
  ([functions-and-parts.md](functions-and-parts.md)).
- `<name>-circuit.json` and `.md`: the circuit report, schema `pcbdc-circuit-report/1`, including a `coverage`
  inventory per board (`pcbdc.circuit.report.coverage`) that blocks nothing
  ([circuit/internals.md](circuit/internals.md), section 12).
- `first-power-on.json` and `.md`: the bring-up sheet, schema `pcbdc-first-power-on/1`, written by
  `pcbdc circuit BOARD --bringup DIR` (`pcbdc.circuit.bringup.write`).
- `pin-map.json`: the processor pin assignment (`pcbdc.pin_plan.write`).
- `manifest.json`, `orientations.json`, `panels/boards.json` and `panel.json`: the manufacturing files below.

## Manufacturing files

[manufacturing.md](manufacturing.md) describes the commands; this section lists the keys.

### Export package and manifest

`pcbdc export` (`pcbdc.export.export`) writes a directory that must be absent or empty. It is written beside the
target and renamed into place when complete.

| Path | Holds |
|---|---|
| `fabrication/gerbers.zip`, `fabrication/drill-report.txt` | Gerber and drill files from `kicad-cli` (zip entries have a fixed date), and its drill report |
| `assembly/bom.csv`, `assembly/cpl.csv` | one BOM line per distinct part and one placement row per assembled part, in the board house's columns (`pcbdc.export.HOUSES`) |
| `assembly/selected-parts.csv`, `assembly/selected-parts.json` | every component with its chosen part and the three status classes (columns `pcbdc.export.INVENTORY`), and the exact selection rows of the board |
| `manifest.json` | what was exported, from what, in which state: schema `pcbdc-export/1`, keys sorted |
| `QUOTE-ONLY.txt` | only with `--quote-only` or failed gates: why the package is not a release |

`--fabrication-only` writes `fabrication/` and the manifest without the `assembly/` directory and the keys that
come from the selection database.

Manifest keys: `schema`, `state` (`checked` or `quote-only`), `meaning`, `manufacturing_release` (always `false`),
`reasons`, `house`, `board` (`file`, `sha256`), `check` (`file`, `board_sha256`, `status`,
`missing_connection_records`, `physical_errors`, `blocking_requirements` as ids), `design` (`name`,
`semantic_hash`), `commands` (the `kicad-cli` command lines with `kicad-cli`, `BOARD` and `OUT/...` as
placeholders), `files` (SHA-256 per file written) and `runtime` (pcbdc version and revision, `dirty`, Python,
platform, `kicad-cli` version). With a selection database it adds `selections` (`file`, `sha256`, `sha256_after`)
and `assembly`: `bom_lines`, `placements`, the references that are `manual`, `excluded` or `other_assembly`,
`without_code`, `imported`, the counts per class (`selection`, `matching`, `qualification`), `rotation` and
`orientations` (`file`, `unverified`: references placed at KiCad's pose for lack of a decided record).

### `orientations.json`

The house orientation records of `pcbdc parts orient` (`pcbdc.orient.load` and `save`), by default beside the
project's `selections.json`. A symbolic link is followed on writing, so the target is rewritten.

```
{"schema_version": 1, "house": "jlcpcb", "records": {"C107626|Package_SO:SO-5-6_4.55x3.7mm_P1.27mm": {...}}}
```

A record key is `LCSC code|board footprint`. Record fields:

| Field | Holds |
|---|---|
| `status` | `solved` (measured, unique), `confirmed` (set by hand, never replaced by a measurement) or `unresolved` |
| `rotation_deg`, `offset_mm` | the house footprint's rotation (counterclockwise from the top) and origin offset `[x, y]` in the unrotated KiCad footprint frame, y down; applied to the KiCad pose by `pcbdc.orient.pose` |
| `coverage`, `residual_mm`, `numbers`, `alternatives` | the evidence: share of house pads on board copper, worst pad-centre distance, shared and differing pad numbers, other rotations that fit |
| `reason` | why a record is `unresolved` |
| `note`, `previous` | a confirmation's justification and the record it replaced |
| `lcsc`, `footprint`, `house_package`, `house_sha256`, `solver`, `measured_on`, `measured_at` | provenance |

### Panel files

`panels/boards.json` in the project maps a short name to a routed board, so a panel definition can call
`Panel.board('core')` without a source: `{"core": {"board": "core_r3", "source": "runs/r7/core_r3/seed-2"}}`.
`source` is relative to the project. `pcbdc clean` also treats the sources named there as in use.

`pcbdc panel` writes the panel board and `panel.json` (schema `pcbdc-panel/1`) into the output directory:
`name`, `definition` and `definition_sha256`, `board` and `board_sha256`, `size_mm`, `separation`, `frame`, `fill`,
`tabs`, `boards` (`name`, `source`, `source_sha256`, `prefix`, `rotation`, `offset_mm`), `sides`, `tab_count`,
`support` and `drc`. `pcbdc export` reads `panel.json` when given a panel directory.

## Simulation results

`pcbdc sim` keeps two kinds of file under `<cache>/sim/` (`<cache>` is `PCBDC_CACHE_DIR`, else `.cache/` in the
pcbdc checkout; both are disposable and are recreated by running `pcbdc sim` again):

- `results/<key>.json`: the result of one deck, keyed by `pcbdc.sim.spice.cache_key` (the deck text, the solver's
  way, path, version and size, and `spice.SETTINGS`): `{ok, plot, scale, vectors {SPICE node: values}, complex,
  solver}`, only the vectors the expectations are measured on. Failed runs are not kept.
- `verdicts/<key>.json`: the row of one expectation, keyed by `pcbdc.circuit.analyses.content_key` (the
  declaration, the netlist and every device with its model). Its evidence holds the corners table, the notes of
  the deck and the solver. Compiling and the circuit report read it; nothing else does.

- `layout/<key>.json`: the copper of a saved board as the KiCad worker read it (`kicad_worker.extract_copper`):
  per net its pads, tracks (with the reference planes under their middle), vias, filled zones and the contacts
  between them, in nm; the board file's SHA-256 is in it. Keyed by `pcbdc.sim.extract.geometry_key` (that hash and
  `extract.FORMAT`). The deck results of a layout evaluation are ordinary `results/` entries: their deck text names
  the board's hash.

Layout rows are not stored under `verdicts/`: they belong to one saved board. A run with `--layout-sim` writes them
into `case.json` (`layout_simulation: {board, rows, seconds}`) and into the check's `requirements` with
`check: layout-sim`; their evidence has `layout: {board, sha256, nets: {net: {source_pin, branches: [{a, b, ohms,
henries, farads, delay_s, line, estimate, sources, what}], pads: {REF.PAD: node}}}, limits}`, where `sources`
are the KiCad ids of the tracks and vias a branch came from.

Every simulated row (netlist or layout) has `evidence.slack: {margin, fraction, limit, unit, value, corner}`: the
worst corner's distance from the limit in the expectation's unit and as a share of the limit; `margin` and
`fraction` are null where the quantity was not found (a rail that never reaches its level).

**Proposals** (`pcbdc.sim.feedback.write_proposals`, schema `pcbdc-sim-proposals/1`): `pcbdc sim BOARD --budgets`
writes `<cache>/sim/proposals/<board>-budgets.json`, `pcbdc sim BOARD --layout PATH` writes
`<cache>/sim/proposals/<board>-layout-<board hash 12>.json`, and a run with `sim_feedback` writes
`sim-proposals.json` in the case directory. Each is `{schema, kind: budgets | attribution, board, proposals,
report}`; `proposals` lists those with an annotation line first, one per connection, each `{kind: distance | width
| length | via | layer, pins or net or pad, maximum_mm or width_mm, annotation (the line to paste, or null),
words, reason, declared}`; `report` is the budgets report (`analyses: [{analysis, kind, at, corner, reviewed,
expectations, sensitivities, budgets, left_out}], criticality, bounds, steps, runs`) or `{attributions: [{id,
margin, fraction, reviewed, branches: [{key, share, contribution, dominant, ends, pull, henries, ohms, farads,
length_mm, layers, widths, vias, estimate, words, action, proposal}]}]}`.

**Rounds** (case reports of a run with `sim_feedback`): `layout_attribution` holds the attributions of the pass
(as above, with `lines`, the text); the best pass's report carries `sim_feedback_rounds: [{round, found (lines),
changed: [{row, pull: [pad, pad], factor, share, declared}], skipped: [{row, branch, reason}], slack_before,
slack_after: [{id, status, margin, fraction, unit}], opens, status, kept}]`.

`power-load:<pin>:<analysis>` rows (printed by `pcbdc sim`, not stored) are `{id, cls: soft, status, reason,
evidence: {pin, analysis, declared {continuous_a, peak_a}, band, average_a, peak_a}}`.

Decks themselves are not kept: they are rebuilt from the board in milliseconds (`spice.Plan(...).deck(corner)`).

## The run directory

What `pcbdc run` writes (`pcbdc.flow.run_boards`); how to read it as a user is in [flow.md](flow.md), "What a run
writes".

![Run outputs and inspection order](diagrams/run-directory.svg)

| Path | Contents | Written by |
|---|---|---|
| `report.json` | the run: `kind`, `recipe`, `options` (every `Recipe` field), `sources` (digests), `library_sha256`, `machine`, `policy` (stage budgets), `boards`, `seeds`, `compilation` (per board the compile report), `engine_options`, `trunk_minimums`, `branch_currents`, `cases` (every case report), `failures`, `summary_lines`, `bundle_dedupe`, `wall_s`, `source_unchanged`, `replay_package`, `readiness` (per board the layout findings, `intent.layout_readiness`) | `run_report`, `run_boards` |
| `summary.md`, `summary.json`, `summary-<board>.png` | what the run found and what to do next (`pcbdc.diagnose`): headline, opens with pads and blockers, stage limits, early warnings, pressure, actions; the JSON names the record of each fact | `pcbdc.diagnose.write` |
| `bundles/<board>/` | the compiled board, one per run ([The bundle](#the-bundle)) | `compile_boards` |
| `bundles/<board>-swaps-s<seed>/` | the bundle of the swapped netlist a case routes, with `pin-swaps.json` | `lowering.pin_swap_pass` |
| `profiles/<board>-seed-<seed>.json` | the layout profile a case handed to the engine | `case_layout_profile` |
| `reproduction/source/` | under `build/` the native library and `build-info.json` the run loaded; with `--replay` or an artifact level above `lean` also copies of the pcbdc and project sources (`project/`), which `report.json` otherwise names by digest | `run_boards` |
| `replay.pdcr` | with `--replay`: the sources, the engine and the command in one content-addressed package (`pcbdc.replay`; `pcbdc replay run` replays it) | `pcbdc.stages.package_campaign` |
| `<board>/seed-<seed>/case.json` | the case report ([internals.md](internals.md), section 8): `status`, `opens`, `error`, `iterations` (every checked row), `retained`, `timing`, `artifact_pruning`, `engine_options` (the process's engine options as the pass starts), `escape_feedback_rounds`, ...; `placement.rejected_by_part` holds the twelve parts with the most rejected poses | `run_case`, `run_seed` |
| `<board>/seed-<seed>/round-<N>/` | the same for feedback round N | `run_case` |
| `<board>/seed-<seed>/final/` | the result: `<board>-routing-NNNN-final-kicad.kicad_pcb` with `.kicad_pro`, `.check.json`, `.connectivity.json`, `.drc.json`, `.rules.json`, `.request.json`, `.export.json`, `.review-evidence.json`, `.iteration.json`, `.pcst`, one PNG per copper layer plus `unresolved` and `access`, and the footprint libraries it uses | `review_with_kicad`, `publish` |
| `<board>/seed-<seed>/placement/`, `fanout/`, `fanout-trial/`, `finish/`, `checked-links/`, `png/`, ... | per stage: checkpoints (`.pcst`), iteration rows, pictures; `finish/plan-summary.json` | the stages |

`NNNN` is the stage sequence number: 0 for the placement, small numbers for the routing stages, 40 and more for the
final review. A complete seed at the `lean` level keeps only `case.json`, `final/`, the placement checkpoint and
`finish/plan-summary.json`; what was removed is listed under `artifact_pruning` in `case.json`
(`pcbdc.artifacts.prune_seed`). Identical files across bundles and views are hard links.
