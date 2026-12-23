# The native engine

pcbdc builds the C++20 engine as a single shared library. The engine reads a binary design compiled
by the Python package. It contains the components, pads, allowed positions, net rules, board outline,
layers and planes.

After placing the components, the engine plans how traces leave each package and cross the board.
It then routes tracks and vias subject to clearance rules and can repair or reshape the copper.
Each stage updates a *candidate*, a copy-on-write board state, and returns a JSON report.

Python exports the candidate for an independent check in KiCad. That check determines whether the
layout passes.

## Engine stages

```
placement  ->  package access  ->  global plan  ->  detailed routing  ->  repair, cleanup, polish
```

The stages are separate calls on the same candidate, and the flow may repeat or skip them.
What each stage owns and hands on is drawn in
[docs/diagrams/engine-stages.svg](../docs/diagrams/engine-stages.svg).
Between routing rounds the flow exports the board, has KiCad check it, and records which pads
the checker found connected (the *repair contract*). Package ownership, package access and
local repair require such a contract for the exact state they work on.

## Stages, files and entry points

| Stage | Files | Exported functions (`api.h`) | Main code inside |
|---|---|---|---|
| Library, options | `api.h`, `options.hpp`, `database.cpp` | `pcbdc_abi_version`, `pcbdc_abi_layout`, `pcbdc_build_fingerprint`, `pcbdc_last_error`, `pcbdc_set_option`, `pcbdc_options` | `guard`, `option_table`, `pcbdc::option` |
| Database and candidates | `engine.hpp`, `database.cpp` | `pcbdc_open`, `pcbdc_close`, `pcbdc_create`, `pcbdc_fork`, `pcbdc_drop`, `pcbdc_counts`, `pcbdc_set_pose`, `pcbdc_get_poses`, `pcbdc_get_pads`, `pcbdc_pad_records`, `pcbdc_query_pads`, `pcbdc_save`, `pcbdc_restore`, `pcbdc_report`, `pcbdc_benchmark` | `Database`, `Candidate`, `SpatialIndex`, `save` |
| Placement | `placement.cpp`, `clusters.hpp`, `joint.hpp`, `coarse.hpp`, `profile.hpp` | `pcbdc_place`, `pcbdc_place_joint`, `pcbdc_place_joint_clearance`, `pcbdc_place_joint_frozen`, `pcbdc_joint_report`, `pcbdc_placement_report`, `pcbdc_placement_clusters` | `PlacementEngine::run`, `PlacementEngine::run_joint`, `PlacementEngine::legal`, `JointEvaluator` |
| Package ownership | `packages.hpp` | `pcbdc_package_capture`, `pcbdc_package_capture_escapes`, `pcbdc_package_prepare`, `pcbdc_package_prepare_targets`, `pcbdc_package_apply`, `pcbdc_package_report` | `package::capture`, `package::prepare`, `package::apply` |
| Package access | `package_access.hpp`, `package_access_conflict.hpp`, `package_access_feedback.hpp` | `pcbdc_package_access_realize` and its variants `_transitions`, `_conflicts`, `_policy`, `_scaled`, `_pads`; `pcbdc_package_access_audit`, `pcbdc_package_access_feedback`, `pcbdc_package_access_replace`, `pcbdc_package_access_negotiate`, `pcbdc_package_access_report` | `package_access::realize`, `package_access::Work::run` |
| Global plan (grid) | `global.cpp` | `pcbdc_global_plan`, `pcbdc_global_plan_realize`, `pcbdc_global_plan_evict`, `pcbdc_global_guides`, `pcbdc_global_summary` | `GlobalPlanner` (`access`, `topology`, `negotiate`, `guides`, `publish_allocations`), `GlobalResources` |
| Global plan (coordinated) | `coordinated.hpp`, `coordinated_corridors.hpp`, `channels.hpp`, `channel_scene.hpp` | `pcbdc_coordinated_plan`, `pcbdc_coordinated_replan`, `pcbdc_negotiated_plan`, `pcbdc_coordinated_plan_mode` | `coordinated::Planner::run`, `channel::Query::route` |
| Detailed routing | `router.cpp` | `pcbdc_evaluate`, `pcbdc_route`, `pcbdc_cancel_create`, `pcbdc_cancel_request`, `pcbdc_cancel_drop`, `pcbdc_connectivity`, `pcbdc_routing_report`, `pcbdc_copper_count`, `pcbdc_get_copper`, `pcbdc_rip_nets` | `Evaluator::run`, `Evaluator::clear`, `audit_connectivity` |
| Repair | `router.cpp`, `local_repair.hpp` | `pcbdc_evaluate` with `PCBDC_ROUTE_REPAIR`, `pcbdc_set_repair_contract`, `pcbdc_repair_links`, `pcbdc_local_repair` | `Evaluator::coupled_repair`, `Evaluator::run_links`, `local_repair` |
| Cleanup | `cleanup.hpp` | `pcbdc_cleanup_copper`, `pcbdc_cleanup_copper_final` | `cleanup_copper`, `cleanup_copper_pass` |
| Polish | `polish.hpp` | `pcbdc_polish_copper` | `polish_copper` |
| Checks and diagnostics | `planes.hpp`, `router.cpp` | `pcbdc_plane_islands`, `pcbdc_access_audit`, `pcbdc_access_conflict_graph`, `pcbdc_copper_legality` | `plane_raster::islands`, `ExactPlanGeometry` |

`geometry.hpp` (floating-point geometry) is used by placement, planning and routing.

## The data model

Everything is defined in `engine.hpp`.

`Database` is the compiled board. `pcbdc_open` maps the file (a FlatBuffers `ir::Design`,
schema in `schema/physical.fbs`), validates it once in the `Database` constructor, and never
changes it. Besides the mapped data it holds the pads of each net (`net_offsets`, `net_pads`)
and, for each component and each rotation its placement domain allows, the rotated pad
positions (`variants`). Its `digest` is the SHA-256 of the file.

`Candidate` is one state of that board. It owns:

| Member | What it is | Written by |
|---|---|---|
| `pages` | poses, 64 components per `Page`; each page carries a lazily built `SpatialIndex` of its pads | `Candidate::set`, placement |
| `routing` (`RouteState`, in `router.cpp`) | the copper (`pcbdc_copper` records), its index (`CopperGrid`), the connectivity audit, per-pad flags, the keys of the evaluation that made it | every routing, cleanup and polish call |
| `global_plan` (`GlobalState`, in `global.cpp`) | guides, plane taps and exact allocations of the last plan | the planners |
| `global_resources`, `channel_resources` | the planning grid for this placement, shared between candidates | the planners |
| `repair_contract` (`RepairContract`) | pad groups an external check found connected | `pcbdc_set_repair_contract` |
| `packages` (`PackageStore`, in `packages.hpp`) | package plans: which copper is owned and may be replaced | the package calls |
| `access` (`PackageAccessState`, in `package_access.hpp`) | per pad, how it gets out of its package, and the escapes laid for that | access realization |
| `dirty` (`DirtyState`) | components moved since the copper was routed | `Candidate::set` |

A candidate is copy-on-write. Each member above is a `shared_ptr` to an object that is not
modified once stored. Copying a candidate (`pcbdc_fork`, or `Candidate trial = c->value;` inside
the engine) copies pointers. `Candidate::set` clones the one page it writes to if that page is
shared; every other operation builds a new state object and swaps the pointer. Almost every
operation that can fail follows the same pattern: copy the candidate, work on the copy, verify,
and assign the copy back only on success. "Rolled back" in a report means the copy was dropped.

Three digests identify a state. `Candidate::pose_digest` covers the board file and all poses.
`Candidate::digest` (the *physical digest*) adds the copper. `RouteState::evaluation_key` also
covers the options and inputs of the evaluation. Calls that act on externally checked results
take the physical digest as an argument and refuse a candidate that has changed since.

Saving and restoring: `save` (called by `pcbdc_save`) writes poses, copper, repair
contract, package store and access state as an `ir::CandidateState` (schema in
`schema/state.fbs`) through `publish`, which replaces the file atomically. `pcbdc_restore`
reads it back for the same board and checks the digests. The global plan is not saved.
Copper restored from a file written by another build of the engine is kept but not trusted:
`revalidate_checked_seed` tests it again with the current rules.

## Build configuration

`CMakeLists.txt` builds one shared library from four translation units. The other twenty files
are included by exactly one of them (`engine.hpp`, `geometry.hpp`, `options.hpp`, `api.h` and
`profile.hpp` by several). The compile uses `-Wall -Wextra -Wpedantic -Werror` and hidden
visibility; only the functions marked `PCBDC_EXPORT` in `api.h` are exported. It needs
FlatBuffers (`flatc` generates `physical_generated.h`, `state_generated.h` and
`global_cache_generated.h` from `schema/`) and OpenSSL for SHA-256.

Include order, top to bottom as the compiler sees it:

```
database.cpp
  engine.hpp            -> api.h, options.hpp, physical_generated.h, state_generated.h

placement.cpp
  geometry.hpp          -> engine.hpp
  joint.hpp             -> profile.hpp, coarse.hpp
  profile.hpp
  ... courtyard geometry, struct PlacementEngine {
        clusters.hpp        (inside the class body, just before report())
      }
  placement_valid, exported functions

global.cpp
  geometry.hpp          -> engine.hpp
  global_cache_generated.h
  profile.hpp
  ... GlobalResources, GlobalNet, GlobalState, GlobalWorkspace, GlobalPlanner,
      global_report and the plan accessors
  channels.hpp          -> channel_scene.hpp   (inside namespace channel, after Footprints)
  coordinated.hpp       -> coordinated_corridors.hpp   (inside struct coordinated::Planner)
  exported functions

router.cpp
  geometry.hpp          -> engine.hpp
  ... copper basics, audit_connectivity, repair contract, persistence, Workspace,
      struct Evaluator, ExactPlanGeometry, routing_report
  packages.hpp
  package_access.hpp    -> package_access_conflict.hpp   (inside struct package_access::Work)
                        -> package_access_feedback.hpp   (inside namespace package_access)
  cleanup.hpp
  polish.hpp
  local_repair.hpp
  planes.hpp
  exported functions
```

Several files are included in the middle of a translation unit. Apart from `api.h`, `options.hpp`, `engine.hpp`,
`geometry.hpp`, `profile.hpp`, `coarse.hpp` and `joint.hpp`, the `.hpp` files are not headers
in the usual sense. They are sections of one translation unit, kept in separate files by topic.
Each uses types and functions defined earlier in its `.cpp` (`Evaluator`, `RouteState`,
`GlobalPlanner` ...) without declaring or including them, so it only compiles at its one
include point. Four of them are pieces of a class or namespace body: `clusters.hpp` holds
members of `PlacementEngine`, `coordinated_corridors.hpp` members of `coordinated::Planner`,
`package_access_conflict.hpp` members of `package_access::Work`, and `channel_scene.hpp` a
struct of namespace `channel`.

Consequences for new code:

- A helper sees everything above its include point in its translation unit and nothing below.
  A helper for polish may use `Evaluator`, `package::` and cleanup, but not `local_repair`.
- Inside a class body the order does not matter: methods in `clusters.hpp` and methods in
  `placement.cpp` call each other freely.
- Most functions in the late-included files are ordinary non-inline definitions. Including
  such a file a second time, or from another translation unit, is a redefinition error.
- Code in another translation unit is reachable only through a declaration in `engine.hpp`.
  `engine.hpp` declares, for example, `routing_copper` and `plan_geometry` (defined in
  `router.cpp`), `routing_guides` and `exact_allocations` (`global.cpp`) and `placement_valid`
  (`placement.cpp`). `RouteState`, `GlobalState`, `PackageStore` and `PackageAccessState` are
  complete in one translation unit only; elsewhere they are opaque.
- A new exported function is declared in `api.h`, defined in the `extern "C"` block at the end
  of the translation unit that has what it needs, and wrapped in `guard`.
- Any change to a file here changes `PCBDC_BUILD_FINGERPRINT` (a hash of the sources computed
  by CMake). Saved routing records the fingerprint, so copper saved by an older build is tested
  again before it is reused.
- Changing a signature or a struct in `api.h` requires a new number in `pcbdc_abi_version`
  (`database.cpp`) and in the `abi` field CMake writes to `build-info.json`.

## The C interface

`api.h` documents every function. The conventions:

- Handles. `pcbdc_database`, `pcbdc_candidate` and `pcbdc_cancel` are opaque pointers
  (their structs are at the end of `engine.hpp`). The caller releases them with `pcbdc_close`,
  `pcbdc_drop` and `pcbdc_cancel_drop`. A candidate keeps its database alive.
- Errors. No exception leaves the library. Every exported function runs its body inside
  `guard` (`engine.hpp`); internal checks throw through `require`. On failure a pointer result
  is `NULL` and an `int` result is `-1`, and `pcbdc_last_error` returns the message. An
  `Unsupported` exception produces a message that starts with `unsupported: `.
- Reports. Most calls return `const char *`: a JSON report held in the thread-local string
  `response`. The library owns it; it is valid until the next call on the same thread.
- Cancellation. `pcbdc_evaluate` takes an optional cancel token. `pcbdc_cancel_request`,
  called from another thread, makes the evaluation stop at its next `Evaluator::budget` check
  and return what it has, with termination `cancelled`.
- Version and layout. `pcbdc_abi_version` returns the interface version (currently 4).
  `pcbdc_abi_layout` returns the sizes of the six interface structs so that the caller can
  compare them with its own definitions before passing any.
- Budgets. Time and work limits are arguments of each call: `seconds`, and in
  `pcbdc_route_options` and `pcbdc_global_options` the expansion and predicate budgets. Running
  out is not an error. The call returns the state it reached and names the reason
  (`termination` in the routing report, for example `deadline` or `expansion-budget`).
- Units. Nanometres, microdegrees, layer bit masks; components, pads and nets by index.
- Threads. Reports, errors and search workspaces are thread-local. Engine options are
  process-wide. One candidate must not be used from two threads at once.

## Engine options

An engine option is a named text value that is not an argument of a call: design data that the
Python flow derives from the board (placement cells, via sizes per net), inputs of one stage
(the layer of a restricted routing pass, copper to lay as given), tuning values and trace
switches. `options.hpp` lists every option in `option_table` with a kind and one line of text:

| Kind | Meaning |
|---|---|
| `design` | derived from what the board declares |
| `stage` | set by the flow for one native call |
| `tuning` | a setting for a whole run |
| `experiment` | an optional alternative behaviour, off unless set |
| `trace` | prints diagnostics to stderr |

Options are set with `pcbdc_set_option(name, value)` and listed with `pcbdc_options`. Setting
an unknown name is an error. The engine reads one with `pcbdc::option("NAME")`, which returns
`nullptr` when the option is not set; an empty value is a value. Most options are read at the
start of the call that uses them. Two are read once per process (`PASSIVE_LEVERS` in
`passive_levers()`, `STITCH_VIAS` in `polish_copper`).

To add an option: add a row to `option_table`, read it with `pcbdc::option` where it is needed,
and state at that place what the value means. Nothing else is required; the Python side learns
the name from `pcbdc_options`.

## Reading order for the large files

Each file starts with a comment that lists its parts, and the large scopes carry banner
comments (`// ---- Width and current rules ----`) at the same boundaries as below.

### `router.cpp`

Before `Evaluator`: `copper_conflict`, `CopperGrid`, `Connectivity`, `RouteState`,
`audit_connectivity`, the repair contract functions, `save_routing` and `restore_routing`,
`Workspace`. After it: `ExactPlanGeometry`, `revalidate_checked_seed`, `planning_seed`,
`routing_report`, the six includes, the exported functions.

`struct Evaluator` is the router, about 3,200 lines. Its sections, with the first function of
each:

| Section | Starts at | What is there |
|---|---|---|
| State and constructor | `reject` | fields; the constructor decides how much existing copper to start from and computes the evaluation key |
| Budget and clearance checks | `budget` | `board_clear`, and `clear`: the one exact legality test for a track or via |
| Width and current rules | `hard_floor` | preferred and hard widths, `hard_neck`, `layer_min`, `trunk_min`, the per-branch rules (`BranchScope`, `branch_via`, `branch_tap`, `branch_charge`, `planned_branch_widths`), ending in `segment_width` |
| Laying copper | `trace` | `via`, `add` |
| Goals | `goals` | `trunk_landings`, `trunk_goals` |
| Package access | `choice_clear` | `pending`, `joint_access`, `report_access_losses` |
| Pattern and maze search | `commit` | `patterns`, `maze`, `failure` |
| Guided realization | `guided_patterns` | `guided_pad` |
| Planes | `realize_planes` | plane taps of the plan |
| Reporting | `detail_report` | JSON of the evaluation |
| Coupled repair | `repair_net_cap` | `regional_candidates`, `net_order_scores`, `coupled_repair`; then `finish` and `run_links` |
| Allocations | `commit_trunk` | `commit_allocation`, `realize_allocations` |
| `run` | `run` | one evaluation from net order to `finish` |

Read `clear`, `trace`, `via`, `add` and `commit` first, then `run`, then `maze`.

### `global.cpp`

`GlobalResources` (the grid and its slots), `GlobalNet` and `GlobalState` (the plan), then
`struct GlobalPlanner`: modes and width classes (`hard`, `trunk`, `cls`, `build_necks`); setup
(`init`, `build_kernels`); terminals and topology (`access`, `topology`); cost model
(`edge_slot`, `cost`, `permitted`); per-branch planning (`branch_planned`, `classify`); one
connection (`patterns`, `search`); one net and the negotiation (`stamp`, `route`, `assess`,
`negotiate`); results (`guides`, `publish_allocations`). Then `global_report`, the two
includes, and the exported functions. `pcbdc_global_plan` shows the calling sequence:
`init`, `access`, `topology`, `negotiate`, `guides`.

### `placement.cpp`

Courtyard geometry (`triangulate`, `triangle_overlap`), then `struct PlacementEngine`: settings
and halos (`pinned`, `inflate`, `prepare_escape_halos`, `pair_margin`); the constructor;
legality (`shapes_overlap` to `legal`, `audit`); smooth placement (`target`,
`optimize_continuous`); legalization (`legalize`) and `run`; joint placement
(`in_domain_move`, `snap_to_grid`, `anneal`, `run_joint`); `clusters.hpp`; `report`. Read
`legal` first: every other step is built on it.

### `clusters.hpp`

Members of `PlacementEngine`. Data (`ClusterMember`, `Cluster`, `owner_ring`); building
(`init_clusters`, `member_pose`); `place_cluster`; cells (`parse_cells`, `attach_cell`,
`held_cells`); `place_cluster_at` (slot generation, joint slot assignment, commit);
`cluster_move`.

### `package_access.hpp`

Data (`Choice`, `Terminal`); `RetainedPaths::retained` (access through existing copper);
`struct Work`: offering a choice (`offer`), generating (`declared_fanout`, `generate`,
`local_refine`), selecting (`compatible`, `solve`, `select_compiled`), `run`, `report`; the
stored state (`AccessWitness`, `PackageAccessState`); then `capture_escapes`, `validate`,
`realize`, `negotiate`, and the functions declared in `engine.hpp` (`access_routing_change`,
`save_access`, `restore_access`, `access_report`). Start at `realize`.

### `packages.hpp`

Data (`PackagePlan`, `PackageStore`); helpers in namespace `package` (`Deadline`, `bounded`,
`current`); trial states (`geometry_state`, `graph`, `preserve`); the boundary (`contacts`,
`verify_contacts`); the operations `capture`, `alternatives`, `prepare`, `apply`;
`validate_store`; `package_routing_change`; `save_packages`, `restore_packages`;
`package_report`. Start at `apply`.

### `coordinated.hpp`

Data (`Branch`, `Alternative`, `Task`); `struct Planner`: `topology` (tasks), exact copper and
conflict tests (`copper`, `conflicts`, `finish`, `add_path`), proposals (`single`,
`channel_alternative`, `make_tree_pattern`, `bundle`), `maps`, selection
(`alternatives_conflict`, `admit`), `negotiate`, `publish`, `run`. Start at `run`, the last
function of the struct.

### `polish.hpp`

One function, `polish_copper`, with steps marked by banners: authored copper; straighten;
pairs; length match; widen; upsize; stitch; verify and store. The helpers `kill`, `put` and
`movable` near the top are used by every step.
With engine option `POLISH_RAILS=1`, step 2 hands the octilinear tracks of power nets to the
rails steps (2r): shift a run sideways before narrowing it, one neck per obstacle, then
straighten, align junctions and remove short pieces; every change goes through `swap_rails`.
Blocked stretches move over with 45-degree joins (`shift_stretch`), branches to pads listed in
`RAIL_LIGHT_PADS` keep their narrow width, and `swap_rails` checks only the neighbourhood of a change.

## Glossary

Terms as the code uses them. Several words have more than one meaning; both are given.

- **Candidate**: one state of the board (`Candidate`): poses plus optional copper, plan,
  contract, package and access state.
- **Copper**: a list of `pcbdc_copper` records. A record is a track (a segment with round ends
  on one layer) or a via (drill, diameter, layer mask).
- **Evaluation**: one run of the router (`Evaluator::run`, behind `pcbdc_evaluate`).
- **Package access**: giving each pad a checked way out of its package before nets are routed
  (`package_access.hpp`). The result per pad is a *witness* (`AccessWitness`): an existing path,
  a laid escape, or a plane tap. `Evaluator::joint_access` is a lighter form of the same idea
  inside one evaluation.
- **Escape**: a short piece of copper that leaves a pad: a stub, or a stub and a via
  (`AccessChoice` in the router, `Choice` in package access). Escapes laid by
  `package_access::realize` are *owned* by the access state.
- **Owned copper**: copper that a package plan or the access state has claimed, with proof of
  what it touches, and that may therefore be replaced. All other copper is only ever added to
  or removed as a whole net.
- **Fanout**: an escape pattern a board declares for a package: vias on rings around it
  (`Work::declared_fanout`).
- **Channel**: (1) in package access, the short straight track of a choice that leads out of
  the pad field (`Choice::channel`). (2) In `channels.hpp`, a region of free space on one
  layer: free intervals that line up over consecutive grid rows (`ChannelResources::Region`).
- **Corridor**: (1) in the router, the area a guided maze search may use: the net's guides
  widened by a halo, plus the surroundings of source and targets (`in_corridor` in
  `Evaluator::maze`). (2) In the coordinated planner, a path with several bends that
  neighbouring connections follow side by side (`joint_corridors`, `corridor_spine`).
- **Global plan**: the result of a planner, stored as `GlobalState`. Advice for the router,
  not copper.
- **Coordinated plan**: a global plan made by `coordinated::Planner`: per *task* (a connection,
  a net tree or a bundle) several *alternatives* of exact copper, and a negotiated selection.
- **Slot**: the unit of the planning grid (`GlobalResources`): one grid edge on one layer for
  one width class, or one via site.
- **Guide**: a rectangle (or via site) of a plan on one layer for one net (`Guide`).
- **Exact allocation**: a planned connection as a complete centreline that the router lays as
  it stands after testing it (`ExactAllocation`, `Evaluator::realize_allocations`).
- **Guided**: an evaluation with `PCBDC_ROUTE_GUIDED`: lay the plan's allocations and taps,
  then connect each remaining pad inside the guides (`guided_pad`).
- **Guided probe**: a guided evaluation with a small budget, run to see how many connections
  a plan yields. `guided_pad` gives each connection a bounded slice of the budget so that such
  a run reaches every pad.
- **Trunk**: (1) the wide part of a power net, laid at its preferred width outside necks
  (`ExactAllocation::trunk_nm`, `Evaluator::commit_trunk`). (2) *Trunk pour*: a pour that is
  the root of a net's track tree (`trunk_plane_nets`). (3) In a bundle, the shared middle
  stretch of the connections.
- **Neck**: the zone around a pad where a net held to a wide width may be narrow
  (`Evaluator::hard_neck`, `narrow_neck`; `GlobalPlanner::build_necks`).
- **Branch**: (1) on a power net with a current per pin, the copper that serves one pin
  (`ir::BranchPin`, `BranchScope`). Each piece of the tree must be wide enough for the branches
  it carries. (2) `coordinated::Branch`: one connection of a task.
- **Branch-only layer**: a layer on which a power net may run only a single load's own branch,
  never copper shared by several loads, and on which nothing may attach to it
  (`branch_layer_ok`, `branch_tap`, `GlobalPlanner::classify`).
- **Backbone**: the track tree of a net that must be joined by real tracks even where it has a
  plane (`PCBDC_ROUTE_BACKBONE_ONLY`).
- **Skeleton**: the power nets routed first and wide, by an evaluation with
  `PCBDC_ROUTE_PRIORITY_ONLY`.
- **Plane tap**: where a pad of a plane net reaches its plane (`PlaneTap`): directly, when the
  pad lies on the plane's layer, or through a stub and a via. A tap shows access to the layer;
  whether the filled plane is connected is checked by KiCad (`plane_raster::islands` estimates
  it).
- **Pair, fat trace**: a differential pair is routed as one trace of width 2w+g for its first
  net (`pair_fat`); `polish_copper` splits it into the two tracks.
- **Link**: (1) a connection a board declares must stay on one layer without vias, routed with
  option `ROUTE_LAYER` (`Evaluator::link_layer`). (2) In `pcbdc_repair_links`, a requested
  connection between two pads. (3) In `clusters.hpp`, the straight line from an owner's pin to
  the pad of the part that serves it.
- **Cell**: (1) an authored placement cell: parts at declared positions in their owner's frame,
  placed as one body, optionally with authored copper (option `CELLS`, `attach_cell`). (2) A
  square of a grid (`CopperGrid`, `GlobalResources`).
- **Cluster**: a device and the small parts it owns, placed in slots beside its pins
  (`clusters.hpp`).
- **Halo**: (1) in placement, extra courtyard clearance kept around a part (`escape_halo_nm`,
  `extra_halo`, `hard_halo`, `component_halo`). (2) In the router, the distance by which
  guides are widened into a corridor.
- **Coupled repair**: transactions that rip up a few nets around an open pad, route the open
  net first and the others again, and keep the result only if it is better
  (`Evaluator::coupled_repair`).
- **Checked contract** (repair contract): pad groups that an external check found connected on
  an exported board (`RepairContract`). Later operations must keep every group connected.
- **Checked seed**: copper that comes with such a contract and from which an evaluation
  continues (`PCBDC_ROUTE_RETAINED_SEED` in the result flags).
- **Retained copper**: existing copper that a planner or an evaluation keeps and works around.
- **Dirty region**: the area a moved component left and the area it entered; nets with copper
  or pads there are routed again (`DirtyState`).

## Known rough edges

- Several functions are very long. `polish_copper` is about 1,000 lines in one function;
  `place_cluster_at` about 580; `Evaluator::run` about 360; `coordinated::Planner::publish`
  about 350. `struct Evaluator` is about 3,200 lines, and package access, cleanup, polish and
  local repair all construct one and reach into its fields.
- Reports are assembled by streaming JSON text by hand into `std::ostringstream`. There is no
  JSON library and no single escaping function: `quoted` (`coordinated.hpp`),
  `package::write_text` and a lambda in `pcbdc_options` each do it.
- Several exported functions differ from a sibling by one parameter and forward to the same
  implementation: `pcbdc_place_joint`, `_clearance`, `_frozen`; the six
  `pcbdc_package_access_realize` variants; `pcbdc_coordinated_plan`, `_replan`,
  `pcbdc_negotiated_plan`, `_plan_mode`; `pcbdc_cleanup_copper` and `_final`;
  `pcbdc_global_plan_realize` and `_evict`; `pcbdc_route` and `pcbdc_evaluate`. Their argument
  checks are copied and differ slightly.
- Most `.hpp` files compile only at one include point (see above). Some carry `#pragma once`
  and some do not; it makes no difference to how they must be used.
- Formatting is uneven. Most files are clang-formatted; `local_repair.hpp`,
  `package_access_feedback.hpp`, `package_access_conflict.hpp` and parts of `router.cpp` are
  written densely, several statements per line.
- Many limits are literals in the code: at most 4,096 components for smooth placement, 16
  width classes and 80 million slots in the planning grid, a 250,000-label cap per maze search,
  512 nodes for the access search of one component.
- Options are read at different moments (see "Engine options"), and `layout_profile()` keeps
  the parsed profile in function-local statics without a lock.
- `LayoutProfile` and `layout_profile()` are in the global namespace; everything else is in
  `pcbdc::native`.
- Some words name two or three different things (channel, corridor, trunk, branch, link, cell,
  halo); the glossary lists them.
- `restore_routing` still accepts an older snapshot version through a separate digest path
  (the `legacy` parameter of `routing_state_digest`).
- `pcbdc_place` stores the poses it reached even when legalization failed (the report says
  `placement-incomplete`); `pcbdc_place_joint` changes the candidate only on success.
