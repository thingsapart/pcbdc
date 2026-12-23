# Troubleshooting

Before changing a board that failed to route, compare several seeds. A single failure may depend on
placement. If the same connection stays open across seeds, check the part positions and routing constraints.

The [run guide](flow.md) covers individual stages, the [design guide](guide.md) covers placement and routing
choices, and the [file reference](formats.md) describes the reports.

## Installing and building

**`pcbdc: command not found`.** The virtual environment is not active. Running `source .venv/bin/activate` or calling
`.venv/bin/pcbdc` fixes it.

**``The native library is not built: run `pcbdc build` before loading a design``** (`pcbdc.engine.NativeError`). The engine is
not built, or was built into another directory. `pcbdc build` builds it. A `PCBDC_BUILD_DIR` setting must be the
same for building and for running.

**`pcbdc build` fails in CMake.** `Could NOT find OpenSSL` or no `flatbuffers/flatbuffers.h` means the development packages are missing
([quick-start.md](quick-start.md), section 1) or CMake needs their location:
`pcbdc build --configure-arg=-DCMAKE_PREFIX_PATH=/opt/homebrew/opt/openssl`. If `flatc` is not found, FlatBuffers is not installed.
The engine is compiled with warnings as errors, so a compiler much newer than the code may fail the build and warrants
an issue report.

**KiCad not found.** A run fails at its first KiCad check, with `KiCad not found: kicad-cli is not on PATH ...`
(pcbdc looks on the `PATH`, then in the standard install locations such as
`/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli`; set `PCBDC_KICAD_CLI` to KiCad's `kicad-cli` otherwise)
or `KiCad worker exited (interpreter ...)` followed by the last lines KiCad's Python wrote (pcbdc could not start
it or it could not `import pcbnew`: set `PCBDC_KICAD_PYTHON` to the interpreter that ships with KiCad).

**Tests skip.** Tests that need the native library, `flatc` or KiCad skip with the reason (`native library not
built: run pcbdc build`, `flatc not found`, `KiCad not found: install KiCad (kicad-cli and pcbnew)`). That is
expected on a machine without them; with `PCBDC_TEST_REQUIRE_ALL=1` they fail instead (`tests/support.py`).

## Compiling and checking without a layout

A mistake in a declaration raises `DesignError` (a `ValueError`) at the line that made it, with the board file
in the traceback. The checks that need no layout ([quick-start.md](quick-start.md), section 5) find these in
seconds and are best run before every routing run.

| Message | Meaning and fix |
|---|---|
| `R1: unbound pins ['2']; use None for intentional NC` | a pad of a part has no net. Bind it, or bind it to `None` when it is meant to stay unconnected. |
| `R1: unknown pins ['3']` | `.pins(...)` names a pin the part was not declared with. Check the pin names against the `pins` mapping of `Board.part`. |
| `R1: connected logical pin absent from footprint` | a declared pin has no pad of that number in the footprint. KiCad pad numbers are what counts: open the footprint. |
| `Unresolved footprint: Library:Name` | no registered footprint has that identity. Call `board.footprints_from(...)` for its folder; the identity is the folder name (without `.pretty`) and the file name. For KiCad's own libraries, name KiCad's directory under `[assets] global` in `pcbdc.toml`. |
| `Missing asset ...` | the file is not in the project's `assets/` or a `global` asset directory. |
| `cell: unknown part`, `relative_placement: unknown component`, `Unknown routing net` | a reference or net name is misspelt, or the part is declared after the call that uses it. |
| `Net width below fabrication floor` | a `route_net` width is under `Fabrication.track_width`. |
| `Native compilation does not yet support these authored features: ...` | the board uses a declaration the engine cannot place or route yet. Remove it or express it another way; the message names it. |
| `Unknown strategy`, `Unknown layout fields`, `Unknown recipe option` | the name is not one pcbdc knows; [reference.md](reference.md) lists every valid one. |

**A failing netlist check** (`pcbdc check BOARD` prints `fail ID: reason` or `unverified ID: reason`, and the
compiler lists the same rows as `blocking`). `pcbdc check` decides what the compiler decides, without compiling:
`pulled`, `rated`, `limit_resistor`, `dissipation`, `power_capacity_margin`, the function checks (`part:REF`,
`function:NAME`), components (`component:NAME`), circuit expectations and the impedance a declared width gives
in the stackup, all from the netlist. The row's `reason`
and `evidence` explain it: `pcbdc receipts BOARD` and `pcbdc circuit BOARD` print them as Markdown (`-o DIR` writes them into
DIR of the project).
A row `unverified` means a fact is missing (a datasheet value, a declared load), not that the circuit is wrong. It
still blocks when the requirement is Hard: `pcbdc check` counts it as unverified and exits 1. A simulated row
stays unverified until `pcbdc sim BOARD` has run on the current content; `pcbdc check` reads its result, it never
starts the simulator. The rows are also in the bundle (`annotation_findings` in `design.json`) and in every check.

**`circuit coverage: ... modes 0 (unchecked)`** or **`circuit not checked: no circuit declarations; ...`** from
`pcbdc check` is an inventory of what the circuit checks look at, not a failure. An area marked `unchecked` has
nothing checked in it; the circuit report's Coverage table names the parts and the declaration that closes each gap.
The exit status changes only with `--fail-unchecked`, which then reports `failed, circuit coverage unchecked`.

## Supplies and charging

| Reason | Meaning and fix |
|---|---|
| `U5: a buck cannot deliver 3.42 V from a VIN minimum of 3 V` | The highest regulated output lies above the lowest input, which a buck cannot deliver at any duty. The input cut-off can be raised, the output lowered, or a buck-boost used. With `headroom_v` stated, the bound is the output plus the headroom. |
| `U5: a boost cannot deliver ... its output follows the input` | The input can reach the set point, and above it a boost passes its input through. |
| `U5: regulated output ... does not fit required ...` | The output is computed from the divider on the netlist with the reference's `vref_tol` and the resistors' `tol`. A different divider, tighter resistors or a part with a tighter reference resolves it. |
| `R10: its tolerance is not stated` | A resistor of a feedback divider or a programming resistor has no `tol`. It is stated from the datasheet with `board.device('R10', resistor(tol=0.01))`. |
| `U5: state headroom_v= ...`, `state uvlo_max_v= ...` | The check needs a bound that the model lacks. The guaranteed value from the datasheet is used, never a typical one. |
| `U5.en: leak_ua is not stated: state enable_leak_ua= ... or enable_pulldown_ohms= in switching_supply(...) of U5` | `m.expect.enabled` cannot solve an EN pin held by resistors without knowing what the pin draws. The EN input current or the internal pull-down comes from the datasheet's electrical table and is stated in the device model. |
| `U5 en is on NET: its level is set in a mode` | This is not a failure. The enable pin is driven, and `m.expect.enabled('U5')` is declared in the mode where it must be on. |
| `U6: ... programs ... above the pack limit` | The charge current at its highest (formula and resistor tolerance) exceeds `charge_current_max_a`. A larger programming resistor lowers it. |
| `U6 ts ... is tied off` | The pack states a charging temperature window, but the charger's TS pin is on a rail or held by fixed resistors only. A thermistor at the pack fixes it, or the pack's own thermistor is wired and its pin named with `sensor=`. |
| `U6: its charge current lives in registers` | The charger is programmed through registers. Its power-up default (`default_current_a=`, `regulation_v=`) is stated from the datasheet with evidence, and what firmware writes later is not checked. |
| `OUT is held up from elsewhere (backfed): with IN reversed, Q1 sees its source at OUT ...` | `reverse_polarity(..., backfed=True)` found no guard. A p-channel FET with its source on the output and its drain on the protection FET's gate, turned on while the input is reversed, is fitted and named with `guard=`. Its drive in each mode is checked with `expect.on` and `expect.off`. |
| a `ratings(ref)` row is unverified | The FET states no `vgs_max` or `vds_max`, and a missing rating leaves the row unverified. Both come from the datasheet. |
| `the pack limits of PACK-1 are not reviewed` | `battery(..., evidence=)` needs a reviewed Evidence with `'electrical'` checked, taken from the pack's own specification. |

## Simulation

Rows `circuit:sim:...` come from `pcbdc sim BOARD` ([simulation.md](simulation.md)). Each unverified reason says what
is missing.

| Reason | Meaning and fix |
|---|---|
| `Not simulated for this content: run pcbdc sim BOARD` | No stored verdict matches the board as it is now. Either it was never simulated, or the netlist, a part, a model or the declaration changed since. Running `pcbdc sim BOARD` resolves it. |
| `ngspice not found: ...` | Neither the `ngspice` program nor KiCad's libngspice was found. Installing KiCad or ngspice, or setting `PCBDC_NGSPICE` to the program or the library, and running `pcbdc sim` again resolves it. |
| `Q1 (nmos) has no SPICE model: ...` | A diode, MOSFET or BJT that the expectation reaches needs a model. `with_model(device, spice_model(...))` supplies one, and `ideal(reason)` suffices when an approximation from the device's stated data is good enough. |
| `Q1: SPICE model ... is not reviewed against the datasheet` | The model's `reviewed=` is empty. The model is compared with the datasheet (thresholds, on-resistance and capacitances at the operating point) and the reviewer is named. A pass on an unreviewed model is never given. |
| `U1.tx: a push_pull port whose state mode M does not give` | A pin of a part without a model drives a net that the expectation depends on. The state is given in the mode (`m.drive`, `m.release`), or the part gets a `.subckt` model. |
| `Numerics: at corner ... with a ten times finer time step ...` | The measurement moved by more than a quarter of its slack when the step was refined. A smaller `step_s` (for AC, more `points`) or a limit with more margin resolves it. |
| note or reason `3V3: on the netlist its N capacitors (...) and its source sit in parallel at one node` | An impedance row on a rail with a source impedance puts every capacitor of the rail in the deck, all at the pin with no copper between them. The number shows whether the capacitors suffice at all, while their placement needs `--layout` (or `--budgets` before layout). |
| impedance row equal to the source impedance alone | The rail is ideal in that analysis because no `source_impedance` is stated, so nothing across it is written. The source impedance is given, or declared with `board.circuit.supply_impedance(...)`. |
| note `ideal capacitors C1, C2: no esr_ohms, esl_henries or srf_hz stated` | An impedance row treated those capacitors as ideal, so it can look better than the real parts above their resonance. `capacitor(esr_ohms=, esl_henries=)` (or `srf_hz=`) is stated from the maker's impedance curve. |
| `the stimulus load on ... acts on no simulated ...`, `load: X is not a pin of the board` | A `load(...)` names a pin that does not exist or is not reached. A net or the `REF.PAD` of a fitted part is given instead. |
| `ngspice did not finish a deck of ...` | The simulation did not converge or exceeded its time limit (`spice.SETTINGS['limit_s']`). A node held by nothing (a capacitor alone, a switch open on both sides) is the usual cause and gets a resistor to a rail. A bistable circuit starts with `start='zero'`, and a long run declares a larger `step_s`. |

The deck of any corner can be read without running anything: `spice.Plan(graph, item['analysis'], nodes).deck(corner)`
prints the circuit ngspice sees, with a table from SPICE names back to nets and parts.

Layout rows (`...:layout:<hash>`, from `pcbdc sim BOARD --layout` or a run with `--layout-sim`) add these.

| Reason or note | Meaning and fix |
|---|---|
| `the layout could not be read: ...` | There is no saved board at the path (a `.kicad_pcb`, or a seed directory with `final/`), no `.request.json` beside it, or KiCad's Python could not be started. The board must stay in its run directory. |
| `NET is not connected on the saved board: A, B; C` | The copper of a net the analysis uses does not join all its pads (the groups are listed), so the board has opens. The net is routed to completion first. |
| `NET: the source pin U2.5 has no pad of that net on the board` | The mode states a rail at a pin that is not on that net in the saved board. The pin name needs correcting. |
| note `NET: a source sits on it at no stated pin` | A rail stated by net (`m.rail(n['3V3'], ...)`) or an AC source without `at=` keeps its net as one ideal node. The rail is stated at the pin that feeds it, for example `at='U1.8'`. |
| note `some inductances are closed-form estimates` | Tracks without a plane under them, and vias, have an inductance that does not know the return path. A failing row deserves more trust than a narrow pass. |

Budgets and attribution (`pcbdc sim BOARD --budgets`, `--layout`, a run with `--sim-feedback`) report these.

| Message | Meaning and fix |
|---|---|
| `no layout terms: the stackup states no permittivity: set Stackup(dielectric_er=(...)) ...` | A budget cannot become millimetres without the line's inductance per length. The laminate's permittivity (and `dielectric_mm`) is stated; the message gives a typical FR-4 value as an example, and the real one comes from the board house. |
| `no layout terms: the board declares no plane` | Line parameters need a reference plane, declared with `board.plane(net, layer=...)`. |
| `inductance A - B: no limit up to ...` | The expectation does not depend on that connection, because another path carries it, so there is nothing to budget. |
| `skipped KEY: ngspice did not finish a variation: ...` | That one rerun failed (a singular matrix or no convergence) and is left out of the sensitivities and budgets, while the others count. If the variation without parasitics fails, the analysis is unverified with the error. |
| `decoupling distance at U1.1: ...` | This is the inductance budget of the injected pin's own connection, in mm on its declared layer, which says how far its capacitors may sit. Each declared distance from that pin follows with `holds it` or `is wider than the simulation allows`. |
| `inductance A - B: fails already without it` | The netlist itself fails at that corner, so the circuit is fixed before copper is budgeted. |
| `models not reviewed: ...` | The budget or attribution rests on an unreviewed model or an ideal approximation. It is printed, but no run round acts on it. |
| `N unknowns left out of the first pass (bound 64)` | The analysis reaches more pads than one pass reruns. `--analysis` narrows it, or the analysis is split by rail. |
| round `skipped: nothing may drive this round automatically` | Every dominant branch was an estimate (vias, no plane), came from unreviewed models, was below a tenth of the shortfall, or wanted a width, layer or via. The proposals are in `sim-proposals.json`. |
| `power-load:PIN:ANALYSIS` fail | The simulated current into the pin exceeds 1.2 times the declared `power_load`. Either the declaration (which sets copper widths) or the model is checked. An unverified row means the simulation draws too little to confirm the declaration, as a part without a model draws nothing. |
| `sim_feedback needs layout_sim` | The recipe asks for feedback rounds without the layout stage they act on. `--layout-sim` adds it. |

## Impedance

| Reason | Meaning and fix |
|---|---|
| `the stackup states no permittivity: set Stackup(dielectric_er=(...)) ...`, `no dielectric thicknesses: set Stackup(dielectric_mm=(...))`, `set Stackup(mask_er=...)` | Impedance, whether at compile time, on the saved board or with `--layout`, needs the board house's figures for every dielectric. The example value in the message is typical and not necessarily the house's, so it is confirmed against the house's stackup table ([guide.md](guide.md), section 6, lists typical values). A default is never typed in. |
| `... straddles the window edge` | The formula's range (the value plus or minus its accuracy, and under solder mask the mask bound) crosses a limit, so the row is neither pass nor fail. The width can be moved to the stated one, the tolerance widened where the standard allows, or an inner layer used. |
| `...; 0.33 mm would give the target` | The declared width misses the target on that layer. Changing `route_net(width_mm=)` or the pair's `gap_mm`, or removing the layer from `layers=`, resolves it. |
| `no width from 0.1 mm ... gives the target` | Not even the narrowest manufacturable track reaches the target on that layer. A wider gap, another layer or a thinner dielectric is needed. |
| `an inner layer with a plane on one side only ... embedded microstrip` | This case is not modelled. A plane on the other side or routing on an outer layer avoids it. |
| `w/h = ... lies outside 0.2..2` (or another range) | The geometry lies outside the formula's stated validity, so no number is given. |
| saved board: `worst ... on F.Cu at (x, y) mm` | This is the place where the routed track is furthest from the window, often a neck at a pad or a stretch over a plane cut-out. |

## Placement

`summary.md` in the run directory (or `pcbdc summary RUN_DIR`) is the starting point after any run. It names each
open's pad, what stands in front of it and the stage that left it, what stopped each stage, and the next actions
([flow.md](flow.md), "What went wrong and what to do next").

**`warning window:REF: ... must lie within their distance of U1: ... takes 48 % of the ... mm2 around it`**, from
`pcbdc check` or at the start of a run, means that the parts a distance rule holds to U1, together with U1 and its
cell, nearly fill the window the placer allows. Starts of the joint placer then fail with
`no-legal-pose-found-in-sampled-domain` for one of them, and the summary's placement line says that more moves would
not help. A larger distance, or putting the part in the cell, resolves it. `error window:...: their courtyards take
130 % of ...` is a window that cannot hold its parts.

**`authored copper refused ... blocked by pad R5.1`** (the summary names the part) arises because a cell's copper
lanes are closed to every part but the cell's members. The blocking part either met the copper's clearance beside a
lane or is a member at its slot. Moving the slot or the copper, or narrowing the part's window, resolves it.

**`note cell:U1: C3 at its slot touches the courtyard of U1`** means that a member at its slot exactly touches its
owner or a sibling. When the summary shows that member off its slot on every seed, the slot moves a little away.

**`error cell:U1: a NET track of the U1 cell is 0.2 mm wide; the net's minimum is 0.25 mm`** makes KiCad reject every
routed board. The track is widened, or the net is given a narrower neck. **`warning width:NET: ... wider than pad
U2.4`** means that the router must neck the net there. The neck (a narrower width at that pad) is declared, or the
pad may stay unjoined.

**`failed Fresh source placement failed independent acceptance`** on the summary line means that the placement was
not legal. `pcbdc place BOARD --seeds 1 2 3 4` takes seconds and prints a status per seed:

- `no-legal-pose-found-in-sampled-domain:REF`: the part's region is full or too small. The region is widened or what
  crowds it is moved; shrinking it further does not help.
- `fixed-anchor-conflict:REF`: two fixed parts, or a fixed part and the board edge, overlap with their clearances,
  escape rooms or cell slots. One of them moves, or the escape room declared for it is reviewed.
- `no start was legalized: ...`: every start of the joint placer failed, and the reasons of the starts follow and are
  read as above.
- `a legal start was annealed and snapped to the grid, then the final legality check refused a pose (N of N parts
  placed); at the poses left: U1 and C1 overlap by 0.50 mm; ...`: the placer gave no further reason. The listed parts
  (courtyard boxes leaving the board or overlapping, which is a hint rather than the placer's exact test) show where to
  look, typically a region too tight for its parts after the grid snap or a cell member at the edge of its region.
  Another seed tells a local problem from a systematic one.
- `cell members off their slot`, authored copper refused (with `--cell-copper`): two cells want the same spot, or a
  cell does not fit where its owner went. See [guide.md](guide.md), section 4.

A placement that fails on the first seed fails on all of them, so the run is stopped and the cause fixed.

**`Fresh source FFC entry failed`** means that a flat-cable connector does not open toward a board edge. The
connector is turned, or a recipe with `ffc_entry = false` is used if that is intended.

**`seed 1 cells: ... refused: C1 @ U1: ...`** means that the placer could not put a member at its slot. The reason
names the obstacle where the placed board shows it: `courtyard or reserve of U2` (another part), `its courtyard at the
slot leaves the board by 0.40 mm`, `it enters a board cutout by ...`, or `it lies 0.30 mm inside the part keep-out
"..." (anchored to its owner)`. A keep-out of the cell's own (`keepouts=`, the area) never refuses a member, but one
declared with `board.exclude(..., anchor=owner)` does, and the compiler warns about it. `pad clearance, or the keep-out
of a part placed after it` remains when nothing fixed meets the slot, and the pads beside the slot are then the place
to look.

**`note ID: A and B are both free: its 3 mm limit is only a pull while placing ...`**, from `pcbdc check` or
`pcbdc compile`, is not a failure. The rule is between two parts that both move, so the placer pulls them together
without holding the limit, and the saved board decides. Where the limit matters, B goes into a cell of A or one of
them is fixed.

**A failing distance requirement** (`pin-proximity`, `decouple`, `relative-placement`) is shown by `pcbdc place`,
which prints every pin-distance constraint against its limit with `*` marking a miss. The part moves into a cell slot
of its owner, or gets a region next to the pin instead of a free one.

**`U1.8 to C3.1 is 3.420 mm (pad centres; ...), limit 3 mm: it cannot be met (decided from fixed geometry)`**, from
`pcbdc check` or `pcbdc compile`, means that both pads are already fixed (both `At(...)`, or inside a
`relative_placement` window whose best case is too far), so no placement can meet the limit. The slot or the fixed
position moves, the part is turned so that its pad faces the other, or the limit is relaxed if the datasheet allows.
Parts in a cell are not decided here: a run reports cell members that are off their slot, and the saved-board check
decides.

## Routing

**The same net or pad stays open across seeds.** Inspect the final `.kicad_pcb` in KiCad or the
`unresolved` image beside it. Check for a blocked escape, components in a routing lane, or pins facing
away from their destination. A minimum trace width may also be too large for a fine-pitch pad.
Section 9 of the [design guide](guide.md) covers changes to placement and routing constraints.

**Different connections stay open on different seeds.** Compare the best results or try a few more seeds.
If the opens cluster in the same area, leave more room there or try a scoped `placement-trials` strategy.

**Zero opens, but a requirement is red** (for example `0 opens | decouple` or `0 opens | part`). The board is
routed and does not meet a declared limit. Find the row in `blocking_requirements` of the final `.check.json`: its
`reason` and `evidence` say what was measured. Copper requirements (`ampacity`, `power-width`, `diff-pair`) are
fixed with width rules, links and layers ([guide.md](guide.md), section 6); a netlist requirement (`part`,
`component`, `circuit`) fails on every seed and is a fix in the source.

**Yellow DRC warnings** are KiCad's design rule check warnings (silkscreen over pads and the like). They do not
block; look at them in KiCad's DRC dialog before ordering.

**`failed` with another message.** Open `case.json` of that seed: `error` says which stage stopped and why, and the
last rows of `iterations` show the checked states before it, each with `accepted` and, when rejected,
`selection_reasons`. `stage_failures` in `report.json` lists stages that failed inside an otherwise finished case.

**A seed takes far longer than its siblings** (more than five to eight minutes for one seed). The summary's
"Time and limits" lines say per stage what stopped it and where the time went; `timing` in its `case.json` splits
the case time. Feedback rounds re-run the whole case, and a fanout trial or repair that keeps failing shows up
there. Fix that before adding seeds. A stage that stopped on its budget while still improving takes
`--budget-scale STAGE=2`; one that stopped against a geometric cause (starts with no legal pose, re-plan rounds that
remove no open) does not get better with more time.

**A pad with no copper at all** (the summary: `no escape was laid at fan-out`): the escapes of its neighbours, a
cell capacitor or a free part stand in front of it. The summary lists them with their distance. A free part there:
try `--escape-feedback 1`, then give the part a window beside the pads. Neighbours' vias: the pin is crowded on
that side; a pin swap or escape room for the row helps. If the same pad fails repeatedly, check its placement constraints.

**A seed gives another result in another invocation**: it should not (each case starts from the run's options and
its own layout profile, and each board gets only its own hard-width nets). The summary's `Coupling:` line names
engine options that still differed between seeds at their start; report it as a defect with that line.

## Export, panels and clean

`pcbdc export` and `pcbdc panel` ([manufacturing.md](manufacturing.md)) refuse instead of guessing. The message names
the cause.

| Message | Meaning and fix |
|---|---|
| `Export refused: ...; Use --quote-only for a quote package.` | the stored check does not belong to this file (the board was edited after the check), has a missing connection or DRC error, or has a blocking requirement. Re-run the check on the exact board. `--quote-only` writes a package for a price quote and lists the reasons; it never becomes a release. |
| `No stored check beside the board (...)`, `No export request beside the board (...)`, `The bundle the board was exported from is missing: ...` | the board left its run directory. The `.check.json` and `.request.json` must stay beside it, and the bundle named in the request must still exist. |
| `Output exists and is not empty: DIR` | the output directory must be absent or empty. |
| `No selection database at ...` | the project has no `selections.json`. Create it as `{"schema_version": 2, "parts": {}, "assignments": {}}` and add the choices, or use `--add-source-assignments` to import the parts the source declares. |
| `footprint mismatch between the chosen part and the board`, `assignment names a part missing from the catalogue` | a selection is stale for this board. The refs follow the message; correct the selection, an export never guesses. |
| `N assembled parts have no decided house orientation: REF (why), ...` | the house's footprint of a part has not been measured or does not fit. `pcbdc parts orient BOARD` measures it; a record that stays `unresolved` is decided with `--confirm ... --note ...` ([manufacturing.md](manufacturing.md), "House orientation"). `--quote-only` places those parts at KiCad's pose and names them. |
| `KiCad positions differ from the exported poses: ...` | the positions `kicad-cli` wrote do not match the poses the board was exported with, so the board file and its compiled design no longer agree. Export again from the run's own board. |
| `references clash on the panel (choose prefixes): ...` | two boards on a panel use the same references: give one a `prefix=` in `p.board(...)`. |
| `NAME: no source given and no entry in ...` | `Panel.board(name)` without a source reads the board and its routed seed from the project's `panels/boards.json`, which has no entry for the name. |
| `the panel falls apart into N pieces: a board or waste piece without a tab` | some part of the panel has no tab to the rest. Add tabs or a frame, or change the arrangement; the sides without a tab are listed. |
| `panel DRC: ...` | KiCad's DRC found errors on the composed panel. The message lists them and `panel.json` records the results. |
| support warnings in `panel.json` | fewer than two tabs, one-sided support with a long lever or less than 3 % of an edge held. They do not stop the export; the arrangement or tab widths may need to change. |

`pcbdc clean` lists run, panel and export directories with the state `kept` (with the reason), `superseded` or
`unrecognised` (not written by pcbdc). Only `--delete` removes anything, and only superseded directories or exactly
those named on the command line. A run that is still needed is listed as kept when a definition in `panels/` or
`panels/boards.json` names it, a bridge job uses it, it changed within `--min-age` hours or git tracks files in it.

## Bridge jobs

A job whose summary reads `Mixed result: K of N seeds routed with 0 opens (s1, s3); s2 2 opens, s4 failed` has
usable seeds and others with opens or an error. The monitor shows it as `mixed`; its exit code stays 1 and jobs that
depend on it still treat it as failed ([bridge.md](bridge.md)).

## Results

**A passing check with zero opens** confirms that KiCad found no missing connections or DRC errors
and that all hard requirements passed. Before ordering, review the parts, datasheets, power budget and
layout for constraints the board source does not cover.

**The board opens in KiCad, but export tools cannot find its design**: the board was moved out of its run
directory. Tools find the compiled bundle through the `.request.json` beside the board; keep them together.
