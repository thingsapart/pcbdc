// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// The C interface of the pcbdc engine: every function the shared library exports.
//
// engine.hpp includes this file first, so all four translation units see it. A caller (the Python
// package, through ctypes) loads the library, checks pcbdc_abi_version and pcbdc_abi_layout, opens a
// compiled board with pcbdc_open and works on candidates created from it.
//
// Conventions, valid for every function below:
//  - On failure a pointer result is NULL and an int result is -1; pcbdc_last_error() then holds the
//    message. No exception crosses this interface.
//  - A `const char *` result is a JSON report in UTF-8, owned by the library. It is thread-local and
//    valid until the next call on the same thread: copy it, never free it.
//  - Handles (database, candidate, cancel token) belong to the caller, who releases them with
//    pcbdc_close, pcbdc_drop and pcbdc_cancel_drop. A candidate keeps its database alive.
//  - Lengths are nanometres, angles microdegrees, layers a bit mask over the board's layer list.
//    Components, pads and nets are indices into the compiled board.
//  - Budgets are arguments: `seconds` is wall time, expansion and predicate budgets count search
//    work. Running out of budget is reported in the result; it is not an error.
//  - Output arrays are allocated by the caller, and `count` must be the size the call expects.
//
// Parts, in declaration order: types and flags; library, errors and options; database and
// candidates; detailed routing; copper checks, cleanup and polish; package ownership; package
// access; checked repair; placement; global planning; eviction helpers; coordinated planning;
// reading copper back.
#pragma once
#include <stddef.h>
#include <stdint.h>
#if defined(_WIN32)
#define PCBDC_EXPORT __declspec(dllexport)
#else
#define PCBDC_EXPORT __attribute__((visibility("default")))
#endif
#ifdef __cplusplus
extern "C" {
#endif

// ---- Types and flags ----
// Opaque handles. A database is one compiled board, read-only. A candidate is one state of that
// board (poses, copper, plans). A cancel token stops a running pcbdc_evaluate from another thread.
typedef struct pcbdc_database pcbdc_database;
typedef struct pcbdc_candidate pcbdc_candidate;
typedef struct pcbdc_cancel pcbdc_cancel;
// Flags of pcbdc_evaluate (a bit mask).
enum {
  // Ignore the candidate's existing copper and route from nothing.
  PCBDC_ROUTE_FRESH = 1,
  // As FRESH, and also rebuild the pad indexes and the connectivity audit instead of reusing them.
  PCBDC_ROUTE_NO_CACHE = 2,
  // Follow the candidate's global plan: lay its allocations and plane taps, then route what is
  // left inside its guides. Requires a plan made at the current placement.
  PCBDC_ROUTE_GUIDED = 4,
  // After a guided pass, rip up and re-route small sets of nets around failed connections
  // (coupled repair). Requires GUIDED.
  PCBDC_ROUTE_REPAIR = 8,
  // Set by the engine in a result that continued from existing copper; not accepted as a request.
  PCBDC_ROUTE_RETAINED_SEED = 16,
  // Route only nets with a declared priority (> 0), wide first: the power skeleton. Unguided.
  PCBDC_ROUTE_PRIORITY_ONLY = 32,
  // Route only nets that must be joined by real tracks even where a plane exists. Unguided.
  PCBDC_ROUTE_BACKBONE_ONLY = 64
};
// A position in nanometres (board coordinates, Y down).
typedef struct {
  int64_t x, y;
} pcbdc_point;
// Where a component sits: origin, rotation in microdegrees, board side. reserved must be zero.
typedef struct {
  int64_t x, y;
  int32_t angle_udeg;
  uint8_t bottom;
  uint8_t reserved[3];
} pcbdc_pose;
// One pad at its current position, as returned by pcbdc_pad_records. net is -1 for an unconnected
// pad; shape and kind are the schema's PadShape and PadType values.
typedef struct {
  int64_t x, y, size_x, size_y, drill_x, drill_y;
  int32_t net;
  uint32_t component, layers;
  uint8_t shape, kind;
  uint8_t reserved[2];
} pcbdc_pad_record;
// One piece of copper. A track runs from (x1, y1) to (x2, y2) on one layer with round ends;
// a via has both ends at the same point, drill_nm > 0, width_nm as its diameter and one bit in
// layers for every layer it joins.
typedef struct {
  int64_t x1, y1, x2, y2, width_nm, drill_nm;
  int32_t net;
  uint32_t layers;
} pcbdc_copper;
// Budgets and settings of detailed routing (pcbdc_evaluate, pcbdc_repair_links, pcbdc_local_repair).
typedef struct {
  // Search work allowed: maze node expansions, and clearance tests against pads and copper.
  uint64_t expansion_budget, predicate_budget;
  // Wall time allowed.
  double seconds;
  // Pitch of the maze grid, 25 um to 1 mm.
  int64_t grid_nm;
  // Orders nets of equal priority; 0 keeps index order.
  uint64_t seed;
  // Cost of one via, expressed as track length.
  int64_t via_cost_nm;
  // Optional settings; zero selects the default behaviour, and a zero field does not enter the
  // evaluation key, so results stay comparable with runs that never set it.
  // repair_trials: cap on coupled-repair transactions (0 = 3).
  // repair_nets: nets per transaction, the target included (0 = 4, at most 16).
  // net_order: PCBDC_NET_ORDER_*, the order of nets of equal declared priority.
  // repair_mode: PCBDC_REPAIR_*, where coupled repair finds nets to rip and what it must preserve.
  uint32_t repair_trials, repair_nets, net_order, repair_mode;
  // search_flags: PCBDC_SEARCH_* bits. reserved must be zero.
  uint32_t search_flags, reserved;
} pcbdc_route_options;
// Bits of pcbdc_route_options.search_flags.
enum {
  // In a guided pass, divide the remaining budget by the pads still open (instead of the whole
  // budget by all pads) and raise the cap per connection from 20k to 100k expansions.
  PCBDC_SEARCH_PENDING_SLICE = 1,
  // Keep up to 128 copper targets per connection instead of 32.
  PCBDC_SEARCH_WIDE_GOALS = 2
};
// Values of pcbdc_route_options.repair_mode.
enum {
  // Rip the nets that failed searches recorded as blockers. Every group of pads connected when
  // the transaction starts must still be connected when it ends.
  PCBDC_REPAIR_BLOCKERS = 0,
  // Rip every net with copper in a window around each open pad, ranked by how much copper it has
  // there. Only the checked contract must hold; copper laid by this call may be re-routed.
  PCBDC_REPAIR_REGIONAL = 1,
  // As REGIONAL, with a history: a net ripped before is less likely to be ripped again, a
  // transaction that connects its target is kept even if up to two more pads become open, and
  // the best state seen is restored at the end of each pass.
  PCBDC_REPAIR_NEGOTIATED = 2
};
// Values of pcbdc_route_options.net_order.
enum {
  PCBDC_NET_ORDER_HASH = 0,     // seeded hash (the default)
  PCBDC_NET_ORDER_DENSITY = 1,  // most foreign pads per mm^2 in the net's box first
  PCBDC_NET_ORDER_SHORT = 2     // smallest half-perimeter first
};
// Budgets and settings of the global planners. grid_nm is the planning pitch (100 or 200 um;
// pcbdc_global_plan_realize also accepts 50 um), iterations the number of negotiation rounds,
// connection_expansions the search work allowed for one connection.
typedef struct {
  int64_t grid_nm;
  double seconds;
  uint64_t expansion_budget, seed;
  uint32_t iterations, connection_expansions;
} pcbdc_global_options;

// ---- Library, errors and options ----
// Version of this interface. It changes whenever a signature or a struct layout changes; the
// caller refuses a library whose version it was not written for.
PCBDC_EXPORT uint32_t pcbdc_abi_version(void);
// SHA-256 of the engine sources and build settings, as a static string. Saved routing records it,
// so copper made by another build is recognised and re-checked before it is reused.
PCBDC_EXPORT const char *pcbdc_build_fingerprint(void);
// Writes the sizes of the six interface structs (point, pose, pad record, copper, route options,
// global options) into output; count must be 6. The caller compares them with its own layouts.
// Returns 0, or -1 on error.
PCBDC_EXPORT int pcbdc_abi_layout(uint32_t *output, size_t count);
// Message of the last failed call on this thread; empty after a call that succeeded. Owned by the
// library, valid until the next call on this thread.
PCBDC_EXPORT const char *pcbdc_last_error(void);
// Engine options (options.hpp): named text settings that are not arguments of a call. They are
// process-wide: set them while no other call is running. value NULL unsets the option.
// Returns 0, or -1 for a name the engine does not know.
PCBDC_EXPORT int pcbdc_set_option(const char *name, const char *value);
// JSON {"known":[{name,kind,text}...],"set":{name:value}}: every option the engine reads, and the
// values set now.
PCBDC_EXPORT const char *pcbdc_options(void);

// ---- Database and candidates ----
// Maps and validates a compiled board (a FlatBuffers file written by the Python compiler).
// Returns a new database handle, or NULL when the file is invalid. Release with pcbdc_close.
PCBDC_EXPORT pcbdc_database *pcbdc_open(const char *path);
// Releases the caller's handle. Candidates made from the database stay valid.
PCBDC_EXPORT void pcbdc_close(pcbdc_database *db);
// New candidate with every component at its authored pose and no copper. Release with pcbdc_drop.
PCBDC_EXPORT pcbdc_candidate *pcbdc_create(pcbdc_database *db);
// Independent copy of a candidate. Cheap: the two share everything until one of them changes.
// Release with pcbdc_drop.
PCBDC_EXPORT pcbdc_candidate *pcbdc_fork(const pcbdc_candidate *candidate);
// Releases a candidate.
PCBDC_EXPORT void pcbdc_drop(pcbdc_candidate *candidate);
// Writes the number of components, pads and nets into output; count must be 3. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_counts(const pcbdc_candidate *candidate, uint32_t *output,
                        size_t count);
// Moves one component. The pose must lie in the component's declared placement domain and keep
// its board side. Existing copper is kept and marked for local re-routing around the part; a
// checked repair contract is dropped. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_set_pose(pcbdc_candidate *candidate, uint32_t index,
                          pcbdc_pose pose);
// Writes the pose of every component; count must be the component count. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_get_poses(const pcbdc_candidate *candidate, pcbdc_pose *output,
                           size_t count);
// Writes the position of every pad; count must be the pad count. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_get_pads(const pcbdc_candidate *candidate, pcbdc_point *output,
                          size_t count);
// Writes position, size, drill, net, component, layers, shape and kind of every pad; count must
// be the pad count. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_pad_records(const pcbdc_candidate *candidate,
                             pcbdc_pad_record *output, size_t count);
// Writes the indices of the pads whose bounding box meets the rectangle on any of the layers.
// A conservative first filter: a hit does not mean the copper touches. capacity must be at least
// the pad count. Returns the number of hits, or -1.
PCBDC_EXPORT int pcbdc_query_pads(const pcbdc_candidate *candidate, uint32_t layers,
                            int64_t x1, int64_t y1, int64_t x2, int64_t y2,
                            uint32_t *output, size_t capacity);
// Writes the whole candidate (poses, copper, repair contract, package and access state) to a
// file, atomically. The global plan is not saved. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_save(const pcbdc_candidate *candidate, const char *path);
// Reads a candidate saved by pcbdc_save for this same board and verifies its digests.
// Returns a new candidate (release with pcbdc_drop), or NULL.
PCBDC_EXPORT pcbdc_candidate *pcbdc_restore(pcbdc_database *db, const char *path);
// JSON summary of a candidate: sizes, memory sharing, total half-perimeter wire length, and the
// design, pose and physical digests that identify its state.
PCBDC_EXPORT const char *pcbdc_report(const pcbdc_candidate *candidate);
// Times candidate copies, wire-length evaluation and pad queries, `repeats` times each.
// Returns the timings as JSON. Does no routing.
PCBDC_EXPORT const char *pcbdc_benchmark(const pcbdc_candidate *candidate,
                                   uint32_t repeats);

// ---- Detailed routing ----
// pcbdc_evaluate with no flags and no cancel token.
PCBDC_EXPORT const char *pcbdc_route(pcbdc_candidate *candidate,
                               pcbdc_route_options options);
// Routes the candidate within the given budgets; flags are PCBDC_ROUTE_* bits. Copper from an
// earlier call is reused where placement and settings still match. The candidate receives the
// new copper together with an exact connectivity audit, also when the budget ran out before
// every net was connected. Returns the routing report (as pcbdc_routing_report), or NULL with
// the candidate unchanged.
PCBDC_EXPORT const char *pcbdc_evaluate(pcbdc_candidate *candidate,
                                  pcbdc_route_options options, uint32_t flags,
                                  const pcbdc_cancel *cancel);
// Cancel token for pcbdc_evaluate. Create one, pass it to the call, and request cancellation from
// another thread; the call then returns with termination "cancelled". Release with
// pcbdc_cancel_drop after the call has returned.
PCBDC_EXPORT pcbdc_cancel *pcbdc_cancel_create(void);
PCBDC_EXPORT void pcbdc_cancel_request(pcbdc_cancel *cancel);
PCBDC_EXPORT void pcbdc_cancel_drop(pcbdc_cancel *cancel);
// JSON of the exact contact audit of the current copper: for each net its groups of connected
// pads, and the number of pads and groups still open. Filled planes are not part of this audit.
PCBDC_EXPORT const char *pcbdc_connectivity(const pcbdc_candidate *candidate);

// ---- Copper checks, cleanup and polish ----
// Raster estimate of each filled plane: its islands, and the plane terminals that reach none.
// A fast check for use between steps; the KiCad fill decides acceptance. Returns JSON.
PCBDC_EXPORT const char *pcbdc_plane_islands(const pcbdc_candidate *candidate, double seconds);
// Removes generated copper that connects nothing (dead ends, redundant stubs), as one checked
// transaction: every group of connected pads, plane copper and package boundary survives.
// Returns a JSON report. The result needs an independent design-rule check.
PCBDC_EXPORT const char *pcbdc_cleanup_copper(pcbdc_candidate *candidate, double seconds);
// As pcbdc_cleanup_copper, and also removes escapes reserved for nets that stayed incomplete and
// redundant local contact loops, keeping every checked pad and plane-anchor group. For the last
// cleanup before export.
PCBDC_EXPORT const char *pcbdc_cleanup_copper_final(pcbdc_candidate *candidate, double seconds);
// Final shaping of complete copper in one checked transaction: lays authored copper, straightens
// staircases, splits and length-matches differential pairs, widens tracks toward the preferred
// width, enlarges and doubles vias on power trunks. Returns a JSON report of what changed.
PCBDC_EXPORT const char *pcbdc_polish_copper(pcbdc_candidate *candidate, double seconds);
// Read-only census of the existing copper: for every pad, the sampled ways out of its package and
// the first object that blocks each. A diagnostic; it proves neither routability nor the lack of it.
PCBDC_EXPORT const char *pcbdc_access_audit(const pcbdc_candidate *candidate, double seconds);

// ---- Package ownership ----
// A package plan records which pieces of existing copper belong to the pins of the listed
// components (their escapes), so that later calls may replace exactly those pieces and nothing
// else. Raw copper is never supplied by the caller. Every call here, and every call of the next
// section that changes copper, requires copper made by this build at the current placement and
// a repair contract (pcbdc_set_repair_contract) recorded for exactly this state.
//
// Creates a plan for the listed components from the current copper. Returns JSON with the new
// plan_id and the package state.
PCBDC_EXPORT const char *pcbdc_package_capture(pcbdc_candidate *candidate,
                                        const uint32_t *components, size_t count,
                                        double seconds);
// As pcbdc_package_capture for a bank of up to 16 components, extending ownership from the first
// track at each pad to the whole local escape. Identical duplicate copper records are merged first.
PCBDC_EXPORT const char *pcbdc_package_capture_escapes(pcbdc_candidate *candidate,
                                                const uint32_t *components,size_t count,double seconds);
// Generates a bounded set of alternative shapes for the owned copper of a plan and stores them as
// proposals, each with a token. Nothing is laid. Returns JSON with the package state.
PCBDC_EXPORT const char *pcbdc_package_prepare(pcbdc_candidate *candidate,
                                        uint64_t plan_id, double seconds);
// As pcbdc_package_prepare, generating alternatives only for the listed pads.
PCBDC_EXPORT const char *pcbdc_package_prepare_targets(pcbdc_candidate *candidate,uint64_t plan_id,
                                                const uint32_t *pads,size_t count,double seconds);
// Replaces owned copper by the proposal named by its 64-character token, atomically: the
// candidate changes only if the result is legal and keeps every checked group connected.
PCBDC_EXPORT const char *pcbdc_package_apply(pcbdc_candidate *candidate,
                                      const char *proposal_token, double seconds);
// JSON of the package state: plans, owned copper, boundary contacts and open proposals.
PCBDC_EXPORT const char *pcbdc_package_report(const pcbdc_candidate *candidate);

// ---- Package access ----
// Package access gives every surface-mount pad a checked way out of its package before nets are
// routed: an existing path, a short escape track, an escape to a via, or a tap into its plane.
//
// Runs the access search without changing the candidate. Returns the full diagnosis as JSON.
PCBDC_EXPORT const char *pcbdc_package_access_audit(const pcbdc_candidate *candidate,
                                             double seconds);
// Chooses one access per pad, compatible across pads, and lays the chosen escapes as copper
// owned by the access state. Returns JSON {"geometry_committed", "state", "diagnosis"}.
PCBDC_EXPORT const char *pcbdc_package_access_realize(pcbdc_candidate *candidate,
                                               double seconds);
// As pcbdc_package_access_realize, also trying staggered via banks for crowded pad rows.
// Optional refinement, off in the ordinary call.
PCBDC_EXPORT const char *pcbdc_package_access_realize_transitions(pcbdc_candidate *candidate,
                                                           double seconds);
// As pcbdc_package_access_realize, with a bounded local re-route of pads whose choices conflict
// (nodes = search budget, 1 to 128).
PCBDC_EXPORT const char *pcbdc_package_access_realize_conflicts(pcbdc_candidate *candidate,
                                                        double seconds, uint32_t nodes);
// Access realization with every setting explicit. nodes = conflict search budget (0 = off).
// flags bit 0: pads of plane nets try their plane taps before escapes;
// bit 1: compact diagnosis (no geometry of the alternatives);
// bit 2: staggered via banks (not together with nodes > 0).
PCBDC_EXPORT const char *pcbdc_package_access_realize_policy(pcbdc_candidate *candidate,
                                                      double seconds, uint32_t nodes, uint32_t flags);
// As pcbdc_package_access_realize_policy, with the stand-off distance of fanout escapes
// multiplied by fanout_distance_multiplier (0.5 to 3; 1 is the ordinary call).
PCBDC_EXPORT const char *pcbdc_package_access_realize_scaled(pcbdc_candidate *candidate,
    double seconds, uint32_t nodes, uint32_t flags, double fanout_distance_multiplier);
// Re-plans access around pads that detailed routing could not connect (at most 64), within one
// local neighbourhood per call. Only escapes owned by the access state may be replaced.
// Atomic: on failure the candidate is unchanged.
PCBDC_EXPORT const char *pcbdc_package_access_feedback(pcbdc_candidate *candidate,
    const uint32_t *failed_pads,size_t count,double seconds,uint32_t nodes);
// JSON of the access state: for each pad the kind of access it has and the copper that proves it.
PCBDC_EXPORT const char *pcbdc_package_access_report(const pcbdc_candidate *candidate);
// For `count` pieces of copper, each labelled with the alternative and terminal it belongs to,
// returns the pairs that cannot coexist under the exact clearance rules. Pieces of one terminal
// are alternatives of each other, never laid together. Read-only.
PCBDC_EXPORT const char *pcbdc_access_conflict_graph(const pcbdc_candidate *candidate,
    const pcbdc_copper *copper, const uint32_t *alternatives,
    const uint32_t *terminals, size_t count, double seconds);
// Tests each piece of copper on its own against the board outline, keep-outs, pads and (unless
// ignore_routed_copper) the existing copper; the pieces are not tested against each other.
// Returns per piece whether it is legal and what blocks it. Read-only diagnostic.
PCBDC_EXPORT const char *pcbdc_copper_legality(const pcbdc_candidate *candidate,
    const pcbdc_copper *copper, size_t count, uint32_t ignore_routed_copper,
    double seconds);
// pcbdc_package_apply followed by access realization, as one transaction with one time budget:
// on any failure the candidate is unchanged.
PCBDC_EXPORT const char *pcbdc_package_access_replace(pcbdc_candidate *candidate,
                                               const char *proposal_token,
                                               double seconds);
// Reserves an access for target_pad, then re-routes the owned path of package plan plan_id from
// root_pad around it. Atomic.
PCBDC_EXPORT const char *pcbdc_package_access_negotiate(pcbdc_candidate *candidate,
    uint64_t plan_id, uint32_t root_pad, uint32_t target_pad, double seconds);

// ---- Checked repair ----
// After an external check (KiCad) of an exported board, the caller records which pads the
// checker found connected: the repair contract. Later routing may add copper but must keep every
// group of the contract connected.
//
// Stores the contract: `pads` grouped by `offsets` (group_count + 1 entries). physical_digest
// must be the candidate's current digest and board_sha256 the hash of the checked board file.
// Changes no geometry. Returns a JSON report.
PCBDC_EXPORT const char *
pcbdc_set_repair_contract(pcbdc_candidate *candidate, const uint32_t *pads,
                       size_t pad_count, const uint32_t *offsets,
                       size_t group_count, const char *physical_digest,
                       const char *board_sha256);
// Routes the requested connections between pad pairs of one net (`count` pairs, two indices
// each), continuing from the current copper. physical_digest must match the candidate, which
// ties the request to the state that was checked. Returns the routing report.
PCBDC_EXPORT const char *pcbdc_repair_links(pcbdc_candidate *candidate,
                                      pcbdc_route_options options,
                                      const uint32_t *pad_pairs, size_t count,
                                      const char *physical_digest);
// Joins the copper group of pad a to that of pad b (same net). Requires a repair contract.
// With ripup = 1, copper of blocking nets inside a window of radius_nm (0.5 to 10 mm) around
// pad a may be removed and re-routed. Atomic: every group of pads connected before, every plane
// anchor and all copper outside the window survive.
PCBDC_EXPORT const char *pcbdc_local_repair(pcbdc_candidate *candidate,
    pcbdc_route_options options, uint32_t a, uint32_t b, int64_t radius_nm,
    uint32_t ripup, const char *physical_digest);

// ---- Placement ----
// Places every movable component: a smooth optimisation, then exact legalization (no overlap,
// inside the board, inside each declared domain). Returns the placement report; its "status"
// says whether a legal placement was found.
PCBDC_EXPORT const char *pcbdc_place(pcbdc_candidate *candidate, double seconds,
                               uint64_t seed);
// Audits the current poses for legality and returns the placement report. Changes nothing.
PCBDC_EXPORT const char *pcbdc_placement_report(const pcbdc_candidate *candidate);
// The placement clusters (an owner and the small parts that move with it) as the placer builds them from the
// design and the current options: {"clustering":bool,"clusters":[{"owner":i,"members":[j,...]}]}. Changes nothing.
PCBDC_EXPORT const char *pcbdc_placement_clusters(const pcbdc_candidate *candidate);
// Joint placement: `starts` seeded smooth placements, each legalized exactly; the best one is
// refined by annealing on the joint objective (wire length, declared relationships, group
// cohesion, power drop, density). The candidate changes only when the result is legal.
// moves > 0 bounds annealing by the number of moves, so results do not depend on machine load;
// seconds is then only a safety limit. moves == 0 bounds it by time.
// boost_pads holds `boosts` pad pairs; the pull between each pair is multiplied by its factor.
// escape_scale_pct scales the room kept around fine-pitch parts for their pin escapes.
// halo_components / halo_nm add clearance around the listed parts during annealing.
// inflation_pct grows that clearance where a coarse routing estimate overflows.
// route_demand weighs a term that moves parts off estimated routing corridors.
// bin_density and bin_target weigh and set the target of an even-spreading term.
PCBDC_EXPORT const char *pcbdc_place_joint(pcbdc_candidate *candidate, double seconds,
                                     uint64_t seed, uint32_t starts,
                                     uint64_t moves, const uint32_t *boost_pads,
                                     const double *boost_factors, size_t boosts,
                                     uint32_t escape_scale_pct,
                                     const uint32_t *halo_components,
                                     const int64_t *halo_nm, size_t halo_count,
                                     uint32_t inflation_pct, double route_demand,
                                     double bin_density, double bin_target);
// Values of the joint objective at the current poses, term by term, and the measured cost of
// `moves` random incremental evaluations (each checked against a full recomputation).
PCBDC_EXPORT const char *pcbdc_joint_report(const pcbdc_candidate *candidate,
                                      uint32_t moves, uint64_t seed);
// As pcbdc_place_joint, with extra courtyard clearance (hard_nm) around the listed components,
// enforced in legalization, annealing and the final audit. Footprints and fabrication rules are
// not changed; the caller records these clearances with the result.
PCBDC_EXPORT const char *pcbdc_place_joint_clearance(pcbdc_candidate *candidate,
    double seconds,uint64_t seed,uint32_t starts,uint64_t moves,
    const uint32_t *boost_pads,const double *boost_factors,size_t boosts,
    uint32_t escape_scale_pct,const uint32_t *halo_components,
    const int64_t *halo_nm,size_t halo_count,uint32_t inflation_pct,
    double route_demand,double bin_density,double bin_target,
    const uint32_t *hard_components,const int64_t *hard_nm,size_t hard_count);
// As pcbdc_place_joint_clearance, with the listed components held at their current pose, as if
// they were authored as fixed. For re-placing part of a board.
PCBDC_EXPORT const char *pcbdc_place_joint_frozen(pcbdc_candidate *candidate,
    double seconds,uint64_t seed,uint32_t starts,uint64_t moves,
    const uint32_t *boost_pads,const double *boost_factors,size_t boosts,
    uint32_t escape_scale_pct,const uint32_t *halo_components,
    const int64_t *halo_nm,size_t halo_count,uint32_t inflation_pct,
    double route_demand,double bin_density,double bin_target,
    const uint32_t *hard_components,const int64_t *hard_nm,size_t hard_count,
    const uint32_t *frozen_components,size_t frozen_count);

// ---- Global planning ----
// JSON report of the candidate's routing state: connected and open pads, work done, why the last
// evaluation stopped, what was reused. (Declared here; it belongs with detailed routing.)
PCBDC_EXPORT const char *pcbdc_routing_report(const pcbdc_candidate *candidate);
// A global plan assigns every connection a coarse path on a grid, negotiated between nets so
// that paths do not compete for the same space. It is stored in the candidate and returned as a
// JSON report. A plan is advice for pcbdc_evaluate with PCBDC_ROUTE_GUIDED: it is neither copper
// nor a proof of connectivity. cache_directory may be NULL; a cached resource grid is verified
// before reuse.
//
// Plans every net as a minimum spanning tree of two-pad connections and publishes guides.
PCBDC_EXPORT const char *pcbdc_global_plan(pcbdc_candidate *candidate,
                                     pcbdc_global_options options,
                                     const char *cache_directory);
// JSON of the stored plan: guides (rectangles per net and layer), plane taps and the outcome of
// each connection.
PCBDC_EXPORT const char *pcbdc_global_guides(const pcbdc_candidate *candidate);
// As pcbdc_global_plan with a wider search, and the negotiated paths are also published as exact
// allocations: the guided evaluation lays them first and searches only for what they miss.
PCBDC_EXPORT const char *pcbdc_global_plan_realize(pcbdc_candidate *candidate,
                                             pcbdc_global_options options,
                                             const char *cache_directory);
// As pcbdc_global_plan_realize, but paths may cross other nets' existing copper at a high cost.
// Reports the nets that would have to be ripped; the plan itself is never laid.
PCBDC_EXPORT const char *pcbdc_global_plan_evict(pcbdc_candidate *candidate,
                                           pcbdc_global_options options,
                                           const char *cache_directory);

// ---- Eviction helpers ----
// Access realization (as pcbdc_package_access_realize_policy) for the listed pads only; other
// pads keep the access they have.
PCBDC_EXPORT const char *pcbdc_package_access_realize_pads(pcbdc_candidate *candidate, double seconds,
    uint32_t nodes, uint32_t flags, const uint32_t *pads, size_t count);
// Removes the routed copper of the listed nets; escapes owned by the access state stay.
// Used with pcbdc_global_plan_evict to re-route blocking nets together with what they blocked.
PCBDC_EXPORT const char *pcbdc_rip_nets(pcbdc_candidate *candidate, const uint32_t *nets, size_t count);

// ---- Coordinated planning ----
// The coordinated planner proposes, for each connection or bundle of parallel connections,
// several exact alternatives (ports, trunks, vias), and negotiates which set of alternatives is
// laid together. Its result is stored like a global plan and realized by a guided evaluation.
//
// The general entry point. retain: plan around the existing copper instead of from nothing.
// negotiated: route whole net trees through the channel graph. diagnostic_mode: 0 full report,
// 1 final view only, 2 summary only; planning effort is the same.
PCBDC_EXPORT const char *pcbdc_coordinated_plan_mode(pcbdc_candidate *candidate,
    pcbdc_global_options options, const char *cache_directory,
    uint32_t retain, uint32_t negotiated, uint32_t diagnostic_mode);
// Short JSON of the stored plan: its report and the per-iteration summaries.
PCBDC_EXPORT const char *pcbdc_global_summary(const pcbdc_candidate *candidate);

// The same planner with retain = 0, negotiated = 0 and full diagnostics.
PCBDC_EXPORT const char *pcbdc_coordinated_plan(pcbdc_candidate *candidate,
                                          pcbdc_global_options options,
                                          const char *cache_directory);
// The same planner with retain = 1, negotiated = 0 and full diagnostics.
PCBDC_EXPORT const char *pcbdc_coordinated_replan(pcbdc_candidate *candidate,
                                            pcbdc_global_options options,
                                            const char *cache_directory);
// The same planner with retain = retain_copper, negotiated = 1 and full diagnostics.
PCBDC_EXPORT const char *pcbdc_negotiated_plan(pcbdc_candidate *candidate,
                                        pcbdc_global_options options,
                                        const char *cache_directory,
                                        uint32_t retain_copper);

// ---- Reading copper back ----
// Number of copper pieces in the candidate (0 when unrouted), or -1 when the copper is stale
// (made at another placement or by another build).
PCBDC_EXPORT int pcbdc_copper_count(const pcbdc_candidate *candidate);
// Writes every copper piece into output; count must equal pcbdc_copper_count. Returns 0 or -1.
PCBDC_EXPORT int pcbdc_get_copper(const pcbdc_candidate *candidate, pcbdc_copper *output,
                            size_t count);
#ifdef __cplusplus
}
#endif
