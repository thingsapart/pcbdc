---
name: pcbdc
description: Design, check, place, route and diagnose a printed circuit board with pcbdc. Use when creating or changing a board in a pcbdc project (pcbdc.toml, boards/*.py), running placement and routing (pcbdc place, pcbdc run), sending that work to another machine with the bridge, or diagnosing compile, check or routing failures.
---

# pcbdc: from board source to a routed, checked board

pcbdc compiles a Python board definition and uses the native engine for placement and routing.
KiCad independently checks the exported layout. The hardware project’s `AGENTS.md` or `README.md`
takes precedence over this procedure.

## Project documentation

In the pcbdc checkout: `README.md` (one page), `docs/quick-start.md` (install, first run, a new project),
`docs/guide.md` (read before a new board: floorplan, placement, cells, pins, power, failed runs),
`docs/reference.md` (every `Board` method, command, recipe option, engine option, environment variable),
`docs/flow.md` (what a run does and writes), `docs/troubleshooting.md` (symptom to fix), `docs/components.md`,
`docs/functions-and-parts.md`, `docs/circuit/`, `docs/bridge.md`, `docs/parts-and-cost.md`, `docs/manufacturing.md` (panels, export, orientation), `docs/library.md`. The API is
`python/pcbdc/board.py` and `python/pcbdc/annotations.py`; each file opens with a docstring listing its parts.

## Project layout

`pcbdc.toml` (`[project] boards, assets, selections`; `[assets] global = [...]` for shared libraries such as
KiCad's own; `[boards]` short names; `[recipe.NAME]` run settings), `boards/<name>.py` with `build()` returning a
`pcbdc.Board`, `assets/footprints/<Library>/<Name>.kicad_mod`, `selections.json`. `runs/` is disposable.

## The working procedure

1. Check locally after every edit (seconds, no engine, no KiCad):
   `pcbdc check BOARD` (one line per problem and per Hard circuit or netlist row that fails or is unverified;
   layout readiness: crowded windows, cell copper narrower than its net, nets wider than their pads; exit
   status 1 on any error; the report also says how much of the board the circuit checks cover, and
   `--fail-unchecked` fails a board with an unchecked area), `pcbdc circuit BOARD`,
   `pcbdc receipts BOARD` (both print their report; `-o DIR` writes it).
   `pcbdc circuit BOARD --bringup DIR` writes the first-power-on sheet (`first-power-on.md` and `.json`): failing
   rows, per-mode measurements and a checklist of unverified rows; it judges no row. A `DesignError` names the line that made it.
   `pcbdc compile BOARD --output DIR` also needs `flatc`; its summary lists layout (cell and fixed-part) conflicts,
   compatibility issues and blocking compile-time requirements, one per line (`--json` for the whole report).
2. Placement check after any change to where parts go: `pcbdc place BOARD --seeds 1 2 3 4` (seconds per
   seed; `--cell-copper` for refused cell copper, `--render` for a picture). Every seed legal, every distance
   limit met (`*` marks a miss), every cell member at its slot. A placement that fails on one seed fails on all.
3. Route 4 to 6 seeds with one recipe: `pcbdc run BOARD --seeds 1 2 3 4` (`--recipe dense` for crowded
   boards). Do not compare runs made with different recipes.
4. Read `summary.md` in the run directory (`pcbdc summary RUN_DIR` for older runs; over the bridge, run that
   command there and read the file). It tallies the opens across seeds by pad, says what stands in front of each
   stuck pad (vias, tracks, parts with their distance), which stage left it, what stopped each stage and whether
   more allotment helps (`--budget-scale STAGE=N`), and lists next actions: automatic options first, then source
   changes. Its headline is the progress line. Then, where needed, per seed `case.json` (`error`,
   `iterations`) and `final/*.check.json` (`blocking_requirements`). If the same issue recurs across seeds, inspect the source.
   If the failures vary, try more seeds.
5. Change one cause per run, and write the lesson into the source next to the decision.
6. Report the result as it is: zero opens means routed, not ready to order. List DRC errors and warnings, failed and
   unverified requirements, what was not declared or checked, and deviations from the request.

A seed that takes more than five to eight minutes has a struggling stage: read `timing` in `case.json` before
adding seeds. Do not edit the project's sources while a run is going: the run records `source_unchanged` and
fails when they change.

## Authoring essentials

- `Board(name, outline=Outline(...), stackup=Stackup(4, routing_layers=(...), copper_oz=..., dielectric_mm=...),
  fabrication=Fabrication(...))`. Millimetres, degrees, y down as in KiCad; pins `'REF.PIN'` by pad number.
- Bind every pad (`None` for an intentional no-connect). Read pin maps from footprints, symbols or
  datasheets, never from memory.
- Datasheet needs: what a chip's datasheet asks for around it (a capacitor per supply pin, CIN/COUT, an inductor, a
  pull-up) goes on its device model with `bypass`, `series`, `pull` and the cited section
  (docs/circuit/datasheets.md), not only into the recipe that adds the parts: then every board that fits the part
  is checked for value, exclusivity and distance. Keep the document's must/should and mark the board's own mm
  limits as such. `path_mm`, `loop_nh` and `returns` limit the routed copper itself: a run measures each seed's
  saved copper, a failing or unverified Hard row blocks the seed, and a path through a plane stays unverified.
  `pcbdc.library` (docs/library.md) holds ready models (`library.part()`) for common parts.
- Placement: `At` for connectors and parts with side-assigned pins; `InRegion(rect, rotations=(r,))` for the
  rest; `relative_placement` and `pin_proximity`/`decouple` for "near that pin". Rotation is part of a pin
  assignment: free the position, fix the rotation.
- Cells (`board.cell`, or `reference_cell` in a component definition with `integrate(..., layout=True)`) put
  members at exact offsets in the owner's frame. Authored copper lives only in cells (`tracks=`, `vias=`), is laid
  before routing, and pieces that do not fit are skipped and reported; keep it inside the cell.
- Processor pins: `board.mcu_pins(mcu, table=...)` with `bus`, `lines`, `adc`, `block`, then `assign()`, and
  `board.permit(pin_swaps=True)`; the table is `mcu/<name>.py` in the project's board directory.
- Power: `power_source`, `power_convert`, `power_series`, `power_load` per mode; then `ampacity`,
  `load_tolerance`, `power_width`; `link` for high-current hops on one layer; `via_current_table`.
  `reverse_polarity(..., backfed=True, guard=REF)` for a supply line that another source can hold up; the mode
  expectation `ratings(ref)` checks a FET's |Vgs| and |Vds| against its limits at every solved corner.
- Every checked annotation declares a requirement with a `check`; a Hard one that does not pass is blocking.
- Timing and frequency (optional): `board.circuit.transient` / `ac` on a mode, then `pcbdc sim BOARD`
  (docs/simulation.md). ngspice is an outside checker; a missing or unreviewed SPICE model gives unverified,
  never pass. `reviewed=` is filled in only after comparing the model with the datasheet.
- Impedance: `board.impedance(net or (a, b), ohms=, tolerance_pct=)` needs `Stackup(dielectric_mm=,
  dielectric_er=)` from the board house; fix a failing compile row by the width it names. The routed board:
  `pcbdc sim BOARD --layout <seed dir>` or `--layout-sim` in a run (layout rows; see docs/simulation.md).
- Simulation to layout: before the floorplan is fixed, `pcbdc sim BOARD --budgets` gives each connection an
  inductance, resistance or capacitance budget in mm at the stackup, with the `decouple` / `pin_proximity` /
  `route_net` line to paste, and the nets by criticality (fewest layout steps before a failure: floorplan those
  first). A failing layout row printed by `--layout` names the tracks behind it and the action. In a run,
  `--layout-sim --sim-feedback 2` pulls the blamed parts together and keeps the better pass; only reviewed models
  and extracted copper drive it. Budgets and proposals are never applied automatically.

## Traps

| Symptom | Cause and fix |
|---|---|
| `Unresolved footprint` | Register its folder with `footprints_from`; the identity is folder name (without `.pretty`) and file name. |
| `fixed-anchor-conflict:REF` | Two fixed parts, or a fixed part and the edge, overlap with clearances, escape rooms or cell slots. |
| `no-legal-pose-found-in-sampled-domain:REF` | The region is full. Widen it or move what crowds it; never keep shrinking zones. |
| A decoupling capacitor misses its distance | A declared `fanout` ring reserves a halo; put the capacitor in a cell slot or drop the ring. |
| Same net open on every seed | A pin wedged with no escape, a blocked lane, a width rule that cannot enter a fine-pitch pad, a part turned the wrong way. Fix the source, not the seed count. |
| Footprint keep-out zones (antennas, sockets) violated | They are enforced only by KiCad's DRC; mirror each with `board.exclude(Exclusion(..., kind='copper'))`. |
| Hand-matched pair copper changed after routing | The recipe's `polish` straightens authored copper too; compare saved lengths, or run with `--no-polish`. |
| `via_dangling`, `isolated_copper` on power copper | A via with copper on one layer only, or a pour without vias: add the stub or stitch it. |
| A link "failed" and the net got thin vias | One end has no copper on the link's layer; check the case report. |
| `KiCad worker exited` | KiCad's Python could not start or import `pcbnew`; set `PCBDC_KICAD_PYTHON`. |

## Working on another machine

The [bridge](../../../docs/bridge.md) defaults to a private local queue for the worker’s selected project.
A VM agent with job access can run code on the host as the worker user. There is no sandbox or isolation
guarantee. Use only explicitly trusted queues, hosts and projects.

```sh
pcbdc bridge status                                    # is a worker alive, and which machine
pcbdc bridge submit --exclusive --wait -- pcbdc run BOARD --seeds 1 2 3 4
pcbdc bridge wait JOB_ID                               # or: log JOB_ID --follow, show JOB_ID
```

For an authorized VM share, use `--shared` with `--dir` or `PCBDC_BRIDGE_DIR` and configure path translation
with `serve --map` or `[bridge] path_map`. Use `--sign-key` for workers that require a client signature.
Keep private keys outside the project and queue. SSH requires an explicit `--remote` and transfers a project
snapshot. Review the transfer exclusions before submitting.

Routing runs use `--exclusive`. A mixed result means some seeds routed but the job failed for dependency
purposes. Submit project scripts as `tools/NAME.py ARGS`. The working directory is the project root.

## Manufacturing files

Details are in `docs/manufacturing.md`. Run these only on a saved board that KiCad has checked.

```sh
pcbdc parts orient RUN_DIR/BOARD/seed-N                # house orientation of each assembled part -> orientations.json
pcbdc panel NAME -o DIR                                # panels/NAME.py: several checked boards on one panel
pcbdc export RUN_DIR/BOARD/seed-N -o DIR               # Gerber, drill, BOM, CPL and a manifest
pcbdc export SOURCE -o DIR --quote-only                # also when a gate refuses; the package is marked for a quote only
pcbdc export SOURCE -o DIR --add-source-assignments    # one-time import of source-declared parts into selections.json
```

- `pcbdc export` refuses unless the stored KiCad check is for exactly that board file (same SHA-256), found it
  complete and left no blocking requirement. `--quote-only` records the failed gates in the manifest.
- BOM and CPL come from `selections.json`, which export never initialises or replaces. A missing or stale
  assignment or a footprint mismatch stops the export and names the references. Manual and excluded parts are
  listed and left out of BOM and CPL.
- A full export needs a solved or confirmed orientation record in `orientations.json` for every assembled part.
  `pcbdc parts orient` measures them; `--confirm CODE|FOOTPRINT=DEG[,DX,DY]` with `--note` records a manual decision.
- Pad-1 marks are added to the silkscreen by default. `Panel.board(name)` without a source takes the board and its
  routed seed from the project's `panels/boards.json`. `pcbdc export PANEL_DIR` writes a panel's files.
- Neither a quote export nor zero opens is a release. Part classes and cost: `pcbdc parts`, `pcbdc cost`
  (docs/parts-and-cost.md).

## Cleaning up

Run directories are evidence, not inputs: note the result (seed, opens, failing requirements, what changed), then
remove superseded runs. Only generated outputs whose sources remain are deleted; never board sources, assets or
`selections.json`.

```sh
pcbdc clean                  # list what is kept and why, and what would go; deletes nothing
pcbdc clean --delete         # delete the superseded directories and log each in cleaned.md
pcbdc clean runs/old --delete    # only these directories, whatever kind they are
```

`pcbdc clean` keeps what panel definitions, `panels/boards.json`, unfinished bridge jobs, git-tracked files and
the `[clean]` table of `pcbdc.toml` name, and anything changed within `--min-age` hours (default 24).
Directories pcbdc did not write are deleted only when named.
