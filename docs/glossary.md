# Glossary

Entries include the source files that define or use each term. The [native engine glossary](../native/README.md)
gives more detail on the C++ implementation.

**Allocation, exact allocation.** A planned connection as a complete centreline that the router lays as it stands
after testing it (`ExactAllocation`, `Evaluator::realize_allocations`; `native/global.cpp`, `native/router.cpp`).

**Analysis.** A transient or AC simulation declared on an operating mode, with the stimuli that change the
mode over time and expectations on nets (`board.circuit.transient`, `board.circuit.ac`;
`python/pcbdc/circuit/analyses.py`), run by `pcbdc sim` ([simulation.md](simulation.md)).

**Annotation, checked annotation.** A `Board` method that records a fact about the design and declares a
requirement that an independent checker decides (`pulled`, `decouple`, `ampacity`, ...;
`python/pcbdc/annotations.py`).

**Artifact level.** How much a routing run writes to disk: `lean`, `stages`, `planner` or `all`, from the
environment variable `PCBDC_ARTIFACTS` (`python/pcbdc/artifacts.py`).

**Attribution.** After layout, the share of a layout row's shortfall each branch of extracted copper accounts
for (its sensitivity times its own value, against the sum of all that cost slack), with the action that would
help (`attribute` in `python/pcbdc/sim/feedback.py`; [simulation.md](simulation.md), "From results to layout").

**Blocking requirement.** A requirement row with class hard and a status other than `pass`; unverified and
unsupported block like a failure. Listed in `blocking_requirements` of the check (`pcbdc.check._check_kicad`).

**Branch.** (1) On a power net with a current per pin, the copper that serves one pin; each piece of the tree
must be wide enough for the branches it carries (`pcbdc.annotations.branch_currents`; `BranchScope` in
`native/router.cpp`). (2) `coordinated::Branch`: one connection of a planner task (`native/coordinated.hpp`).

**Branch-only layer.** A layer on which a power net may run only a single load's own branch, never copper shared
by several loads (`Board.route_net(branch_only_strict=)` in `python/pcbdc/board.py`; `branch_layer_ok` in the
engine).

**Bring-up sheet.** The first-power-on sheet written by `pcbdc circuit BOARD --bringup DIR`: failing rows first ("Do not power before resolving"), then one section per operating mode with the measurements, probe pads and expected ranges, and a checklist of unverified rows. A value appears only where a row that is not unverified solved it on verified part data; otherwise the sheet says "not established". It adds and judges no row (`python/pcbdc/circuit/bringup.py`).

**Budget.** Before layout, the largest value of one layout parasitic (the inductance or resistance in a pad's
connection, a net's capacitance to the reference) at which every expectation of an analysis still holds, found by
bisection and translated into a distance, width or length (`pcbdc sim BOARD --budgets`; `budgets` in
`python/pcbdc/sim/feedback.py`). Not to be confused with a declared power budget (`power_load`).

**Bundle.** The directory a compilation writes: `design.json`, `design.pcir`, the assets, reports and the manifest
`bundle.json` (`pcbdc.compiler.write_bundle`). See [formats.md](formats.md).

**Candidate.** One state of a board in the engine: poses plus optional copper, plan, repair contract, package and
access state. Copy-on-write, so `fork()` is cheap (`pcbdc.engine.Candidate`; `Candidate` in `native/engine.hpp`).

**Case.** One routed board of a run (board, seed, variant) with its result file `case.json`
(`run_case` in `python/pcbdc/stages.py`).

**Cell.** (1) A placement cell: parts at declared positions in their owner's frame, placed as one body, with
optional copper of its own (`Board.cell`, `Integration.cell`; engine option `CELLS`). (2) A square of a grid
(`CopperGrid`, `GlobalResources` in the engine).

**Channel.** (1) In package access, the short straight track of a choice that leads out of the pad field
(`Choice::channel`). (2) A region of free space on one layer that several connections can share
(`native/channels.hpp`).

**Checked-complete.** The check status `checked-routing-complete`: KiCad's DRC found no errors, no connection is
missing and the independent copper audit found nothing (`pcbdc.check._check_kicad`). It says nothing about other
requirements; see blocking requirement.

**Checked contract, repair contract.** The pad groups an external check found connected on an exported board.
Later engine operations must keep every group connected (`RepairContract` in `native/engine.hpp`;
`pcbdc.engine.Candidate.protect_checked_connectivity`).

**Charger, pack limits.** A battery charger device (`charger(...)`: its programming formula, regulation voltage,
temperature-sense pad) and what a pack allows while charged (`battery(...)`: charge voltage and current limits, a
temperature window), checked together by the contract `charge_limits`.

**Claim.** One of the three things a part's evidence can be checked for: `pads`, `electrical`, `mechanical`. A
claim is verified for the part fitted or not (`claim` in `python/pcbdc/circuit/devices.py`).

**Component.** (1) A part on the board (`Component` in `python/pcbdc/board.py`). (2) A reusable circuit: a
definition made with `@component` and its integrations on boards (`python/pcbdc/components.py`).

**Contract (circuit).** What a circuit must do, as a registered function over the conduction graph, declared with
`board.expect.NAME(...)`; one row each (`python/pcbdc/circuit/contracts.py`). Not the repair contract.

**Coordinated plan.** A global plan made by the coordinated planner: for each task (a connection, a net tree or a
bundle) several alternatives of exact copper, and a negotiated selection (`coordinated::Planner` in
`native/coordinated.hpp`; `pcbdc_coordinated_plan`).

**Corner (simulation).** One set of values for the quantities with a declared spread (rail tolerance, resistor
`tol`, capacitor `tol` and `derating`): nominal, each at its low and high end alone, all low, all high
(`spice.Plan.corners` in `python/pcbdc/sim/spice.py`). The DC solver of modes has corners of its own.

**Coverage (circuit).** An inventory of what the circuit checks look at, one line per area: `models`, `evidence`,
`used`, `supplies`, `modes`, `analyses` and the informational `needs`, each with covered and total counts and what
closes the gap. An area in which nothing is checked is `unchecked`. It is no requirement and changes no row;
`pcbdc check --fail-unchecked` makes an unchecked area fail the board (`pcbdc.circuit.report.coverage`;
[circuit/reference.md](circuit/reference.md)).

**Criticality.** Per net, how many typical layout steps (1 nH, 10 mohm, 10 pF) on its worst connection its
tightest expectation can take before it fails; the smallest are laid out first (`criticality` in
`python/pcbdc/sim/feedback.py`).

**Cross-section.** The geometry a track forms with its reference planes: width, copper thickness, the dielectric
heights to the planes above and below and their permittivity; it decides the kind of line (microstrip, stripline)
and its impedance (`transmission.cross_section`; `python/pcbdc/transmission.py`). The compiler records the
stackup's materials as `intent['cross_section']` for boards with impedance or analysis declarations.

**Corridor.** (1) In the router, the area a guided maze search may use: the net's guides widened by a halo. (2) In
the coordinated planner, a path with several bends that neighbouring connections follow side by side
(`native/coordinated_corridors.hpp`).

**Coupled repair.** Transactions that rip up a few nets around an open pad, route the open net first and the
others again, and keep the result only if it is better (`Evaluator::coupled_repair` in `native/router.cpp`).

**Delay per length.** The time a signal needs per metre of line, sqrt(er_eff) / c (`Line.delay_s_per_m`).

**Device, device kind.** A device is the part fact: which pad of a part has which role (gate, anode, a named
port), with its limits and evidence (`Device` in `python/pcbdc/circuit/devices.py`). A device kind is a
registered constructor such as `nmos` or `resistor`, with the elements it contributes to the graph
(`python/pcbdc/circuit/kinds.py`).

**Effective permittivity (er_eff).** The permittivity of a uniform material in which a line would have the same
speed: between 1 and the dielectric's er for a microstrip (part of the field is in air), equal to er for a stripline.

**Escape.** A short piece of copper that leaves a pad: a stub, or a stub and a via (`Choice` in
`native/package_access.hpp`).

**ESR, ESL, self-resonant frequency.** A real capacitor's equivalent series resistance and inductance, and the
frequency 1 / (2 pi sqrt(ESL C)) above which it behaves as an inductor (`capacitor(esr_ohms=, esl_henries=,
srf_hz=)`). Without them a simulated capacitor is ideal, and impedance rows say so.

**Evidence.** For which exact part a device model was compared with which document, and which claims were
compared (`Evidence` in `python/pcbdc/circuit/devices.py`).

**Fanout.** An escape pattern a board declares for a package: vias on rings around it (`Board.fanout`;
`Work::declared_fanout` in `native/package_access.hpp`).

**Fixed geometry (decided from).** A distance requirement whose pads cannot move relative to each other (parts
fixed with `At(...)`, or a `relative_placement` window) is decided when the board compiles
(`intent.proximity_bounds`); the saved board checks it again.

**Global plan.** Where each connection should run, as advice for the router, not copper: guides, plane taps and
exact allocations (`GlobalState` in `native/global.cpp`; `pcbdc.engine.Candidate.global_plan`).

**Guide.** A rectangle (or via site) of a plan on one layer for one net (`Guide` in the engine).

**Guided.** An evaluation that lays the plan's allocations and taps, then connects each remaining pad inside the
guides (`PCBDC_ROUTE_GUIDED`, `guided_pad` in `native/router.cpp`).

**Hard, soft (and conditional, unknown).** The class of a requirement: how binding it is (`Hard`, `Soft`,
`Conditional`, `Unknown` in `python/pcbdc/board.py`). Only hard requirements block.

**Headroom (supply).** The least input voltage above its output a buck regulator needs at its load
(`switching_supply(headroom_v=)`); a linear supply's is its dropout (`dropout_max_v`).

**Impedance (characteristic, differential).** Z0 of a line, the ratio of voltage to current of a wave on it; a
pair's differential impedance is twice its odd-mode impedance. Required with `board.impedance` and decided from
the cross-section ([simulation.md](simulation.md), level 2).

**Ideal approximation.** A declared stand-in for a maker's SPICE model, built from the device's own stated data
(`ideal(reason)` with `with_model`; `python/pcbdc/circuit/analyses.py`); every row it affects names it.

**Layout row, layout parasitics.** The row of an analysis expectation evaluated with the saved board's copper in
the circuit, id `<expectation id>:layout:<board hash>`; the parasitics are the resistance, inductance and
capacitance of that copper (`python/pcbdc/sim/extract.py`, [simulation.md](simulation.md), level 3).

**Load stimulus.** A current drawn from a net or pin into a reference during an analysis: constant, a step or a
pulse (`t.load(...)`; `python/pcbdc/circuit/analyses.py`), the way to simulate a load step on a supply.

**Link.** (1) A connection a board declares must stay on one layer without vias (`Board.link`;
`pcbdc.lowering.route_links`). (2) In `pcbdc_repair_links`, a requested connection between two pads. (3) A part kind
that conducts like a wire: an inductor, ferrite, fuse or 0 ohm part (`link` in `python/pcbdc/circuit/kinds.py`).

**Microstrip, stripline.** A track over one reference plane with air (or solder mask) above it, and a track
between two planes inside the board; offset when the two planes are not equally far (`transmission.microstrip`,
`transmission.stripline`).

**Mode.** An operating state of a circuit: rail voltages, driven and released ports, switch states, and what must
hold in it, checked on a DC solution (`python/pcbdc/circuit/modes.py`).

**Neck.** The zone around a pad where a net held to a wide width may be narrow; `neck_min_mm` sets a hard minimum
per layer (`Board.route_net`, `pcbdc.physical.neck_minimums`; `Evaluator::hard_neck`).

**Need, datasheet need.** What a part's datasheet asks for around it (a capacitor per supply pin, an inductor
between two pins, a pull-up), stated on its device model with `bypass`, `series` or `pull` and checked on every
board that fits the part; its provider is found in the wiring, one per slot for exclusive needs
(`python/pcbdc/circuit/support.py`; [circuit/datasheets.md](circuit/datasheets.md)).

**Net tie.** A part on a KiCad net-tie footprint that joins two nets in copper at one place while routing and checks
keep them apart. It stays out of the BOM and position files, and the circuit sees a 0 ohm link
(`Board.net_tie`; [guide.md](guide.md), section 4).

**Numerics check.** Every simulation deck runs twice, the second time with a finer time step or more points and
a tighter tolerance; a measurement that moves by more than a quarter of its slack is unverified
(`spice.settled` in `python/pcbdc/sim/spice.py`).

**Opens.** Missing connections: pads of a net that the copper does not join. The check counts them as
`missing_connection_records` (KiCad's unconnected items); the engine has its own count, which never decides.

**Orientation correction, orientation record.** The rotation and origin offset that turn KiCad's pose of a part into
the pose the assembly house's own footprint of that part expects, stored per (LCSC code, footprint) in
`orientations.json` with the status `solved`, `confirmed` or `unresolved`. Measured by `pcbdc parts orient`; a full
export needs a decided (`solved` or `confirmed`) record for every assembled part (`python/pcbdc/orient.py`;
[manufacturing.md](manufacturing.md)).

**Package access.** Giving each pad a checked way out of its package before nets are routed: an existing path, a
laid escape or a plane tap, recorded per pad as a witness (`native/package_access.hpp`;
`pcbdc.engine.Candidate.package_access_realize`).

**Pad-1 mark.** A silkscreen ring with a fence (or a bracket where no ring fits, and a bar at the cathode of a
polarized part) beside pin 1 of each assembled part whose orientation matters. Parts that look the same after any
turn get none (`python/pcbdc/marks.py`; [manufacturing.md](manufacturing.md)).

**Panel.** Several checked boards composed into one manufacturing panel with channels or V-cuts, an optional frame
and tabs with mouse bites, defined in `panels/NAME.py` and built by `pcbdc panel`. `Panel.board(name)` without a
source takes the board and its routed seed from the project's `panels/boards.json`
(`python/pcbdc/panel.py`; [manufacturing.md](manufacturing.md)).

**Physical digest.** The digest of a candidate's poses and copper (`Candidate::digest`). Calls that act on a
checked result take it and refuse a candidate that has changed since.

**Plane tap.** Where a pad of a plane net reaches its plane: directly, or through a stub and a via (`PlaneTap` in
the engine). Whether the filled plane is connected is decided by KiCad.

**Proposal.** A change a simulation result suggests, for the author to accept: an annotation line to paste
(`decouple`, `pin_proximity`, `route_net`) or an action in words (a via, a layer), written to a proposals file
(`write_proposals` in `python/pcbdc/sim/feedback.py`; [formats.md](formats.md)). Only the placement pulls of a
run's `sim_feedback` round act without the author.

**Quote-only.** The state of an export written with `pcbdc export --quote-only` when its gate did not pass: the
package is for a price quote, lists the reasons in `QUOTE-ONLY.txt` and the manifest, and is never a release
(`python/pcbdc/export.py`; [manufacturing.md](manufacturing.md)).

**Receipt.** The report of the function check: what was looked at for every part and link, written by
`python -m pcbdc.functions BOARD` (`collect`, `markdown`, `write` in `python/pcbdc/functions.py`).

**Recipe.** One named value for every option of a run (`Recipe` in `python/pcbdc/flow.py`): which stages run,
their budgets, the placer and router settings. Built-in: `small` and `dense`; a project adds `[recipe.NAME]` in
`pcbdc.toml`. **Stage recipe**: the order of the stages, `stages()` in the same file.

**Requirement.** A declared statement `{id, cls, text, check}` in `intent['requirements']`, with the name of the
checker that decides it (`Board.requirement` in `python/pcbdc/board.py`). The check gives it a row with a status.

**Row.** The result shape of every check: `{id, status, reason, evidence}`, with status `pass`, `fail` or
`unverified` (`pcbdc.annotations.findings`, `pcbdc.circuit.contracts.row`).

**Seed.** An integer that makes a randomised step repeatable. Placement and routing calls take one; a search tries
several per configuration (`python/pcbdc/search/seeds.py`).

**Semantic hash.** SHA-256 of a compiled design in canonical JSON; it identifies what was compiled
(`design['semantic_hash']`, `pcbdc.compiler.add_typed_intent`).

**Sensitivity.** The change of an expectation's slack per unit of one element (a parasitic, or the scale of a
branch of copper), by one rerun at a stated step (`sensitivities` in `python/pcbdc/sim/feedback.py`).

**Slack.** How far a measured value is from its limit at the worst corner: `margin` in the expectation's unit
(negative when it fails) and `fraction`, the margin as a share of the limit (`evidence.slack` of every simulated
row; `slack_of` in `python/pcbdc/sim/feedback.py`).

**Slot.** (1) The unit of the planning grid: one grid edge on one layer for one width class, or one via site
(`GlobalResources` in `native/global.cpp`). (2) A member's position in a placement cell (`Board.cell`,
`pcbdc.lowering.cell_slots`). (3) A permit to run one KiCad check at a time (`pcbdc.check.checker_slot`).

**SPICE model.** A part fact like the pad map: the text of a `.model` card or `.subckt` with its source, hash,
valid range and review (`spice_model`, stored in the device's `props['spice']`; `python/pcbdc/circuit/analyses.py`).

**Stage.** (1) One of the five engine steps: placement, package access, global plan, detailed routing, repair
(see [internals.md](internals.md), section 4). (2) One step of a run, which may call several engine steps and a
check (`python/pcbdc/stages.py`).

**Stackup materials.** The dielectric data of `Stackup`: `dielectric_mm` (thickness of each dielectric from the
top), `dielectric_er` (relative permittivity of each), `loss_tangent`, `mask_mm` and `mask_er`. Impedance and
layout-parasitic rows need them and are unverified without them; their values come from the board house, never
from a default ([guide.md](guide.md), section 6).

**Transmission line (in a deck).** A branch of extracted copper whose delay reaches a sixth of the fastest edge of
an analysis, written as an ngspice `T` element instead of lumped R, L and C (`extract.is_line`).

**Trunk.** (1) The wide part of a power net, laid at its preferred width outside necks; its minimum per layer is
`trunk_min_mm` (`Board.route_net`, `pcbdc.annotations.trunk_minimums`, `Evaluator::commit_trunk`). (2) A trunk pour: a pour
that is the root of a net's track tree. (3) In a bundle of connections, the shared middle stretch.

**Verdict (simulation).** The row `pcbdc sim` stored for one expectation, under a key of the declaration, the
netlist and the devices (`analyses.content_key`); compiling and the circuit report read it and never simulate.

**Variant.** A population variant: which parts are fitted (`Board.part(..., population=)`, `Board.assemblies`).
Circuit checks are evaluated in every variant and the worst row counts.
