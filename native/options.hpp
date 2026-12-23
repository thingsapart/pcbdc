// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Engine options: named text settings and per-stage inputs that are not arguments of a native call.
// Included by engine.hpp right after api.h, so every translation unit can call pcbdc::option().
//
// Options are set through pcbdc_set_option (database.cpp), which the Python package wraps. A value
// is text. An option that is not set is absent (nullptr), which is not the same as an empty value.
// Options are process-wide: set them while no native call of this process is running. A worker
// process does not inherit them; the Python side passes its snapshot to each worker it starts.
//
// Every option the engine reads is listed in option_table, and setting an unknown name is an error.
// To add an option: add a row to option_table (name, kind, one line of text), read it where it is
// needed with pcbdc::option("NAME"), and state at that place what its value means.
//
// Parts: OptionInfo and option_table; the Options store; option_info and option (lookup).
#include <atomic>
#include <cstdint>
#include <map>
#include <mutex>
#include <string>

namespace pcbdc {
struct OptionInfo {
  const char *name, *kind, *text;
};
// kind: design = derived by the Python flow from what the board declares; stage = set by the flow for
// one native call; tuning = a setting for a whole run; experiment = an optional alternative behaviour,
// off unless set; trace = prints diagnostics to stderr.
inline constexpr OptionInfo option_table[] = {
    {"CELLS", "design", "placement cells: OWNER|PART|dx_nm|dy_nm|rot_deg;..."},
    {"RELATIVE", "design", "hard relative placement: A|B|dx_lo|dx_hi|dy_lo|dy_hi;... (nm, B minus A)"},
    {"NET_VIAS", "design", "via size per net from the via current table: net|diameter_nm|drill_nm;..."},
    {"NET_EXIT", "design", "exit pad of a cell's net: net|x_nm|y_nm;..."},
    {"NET_LAYER_COST", "design", "layer cost per net: net|layer|pct;..."},
    {"AREA_COST", "design", "area cost: layer|x1|y1|x2|y2|pct|net;..."},
    {"PAIRS", "design", "differential pairs: a|b|width_nm|gap_nm;..."},
    {"HARD_WIDTH_NETS", "design", "nets with a declared power width, comma separated"},
    {"AUTHOR_COPPER", "stage", "copper to lay as given: net|layer|width_nm|x1|y1|x2|y2;... (a via: net|via|diameter|x|y|drill)"},
    {"AUTHOR_ONLY", "stage", "polish lays the authored copper and does nothing else"},
    {"ROUTE_LAYER", "stage", "restrict this routing call to one layer (declared links)"},
    {"ROUTE_ONLY", "stage", "restrict this routing call to these nets, comma separated"},
    {"NECK_PAD_LAYERS", "stage", "neck only under pads of the track's own layer"},
    {"HARD_WIDTH_FLOOR_PCT", "stage", "hard width floor as a share of the preferred width (default 100)"},
    {"PLAN_POWER_WIDTHS", "tuning", "1: plan power nets at their preferred width; 2: and hold it as a hard floor"},
    {"MAZE_LABELS", "stage", "label budget of the maze router for this call"},
    {"PAIR_ONLY", "stage", "the pair stage routes the listed pair and nothing else"},
    {"PAIR_SIDE", "stage", "side on which the partner is split from the fat trace"},
    {"PAIR_TAIL_NM", "stage", "length of the uncoupled tail at a pair's end"},
    {"PAIR_BRIDGE", "stage", "nets whose pair ends are bridged in this call"},
    {"PAIR_DEFER", "stage", "partner nets left for the split step"},
    {"PAIR_SPLIT_OFF", "stage", "later polish passes keep pair tracks as laid"},
    {"PAIR_MATCH_NM", "stage", "polish trombones the shorter net of each listed pair until its skew is within this length"},
    {"POLISH", "tuning", "the review stages run the copper polish pass after cleanup (read by pcbdc.stages)"},
    {"PASSIVE_LEVERS", "tuning", "ownership and typed partner pulls in placement"},
    {"CLUSTER_PLACEMENT", "tuning", "owner-relative cluster placement (needs PASSIVE_LEVERS)"},
    {"CLUSTER_GAP_UM", "tuning", "gap from an owner's courtyard to its slot row"},
    {"CLUSTER_RING_UM", "tuning", "reserved ring around an owner during legalization"},
    {"LAYOUT_PROFILE", "tuning", "path of a layout profile JSON"},
    {"LAYER_DIRECTION_BIAS", "tuning", "preferred direction per layer in the global planner, percent"},
    {"STITCH_VIAS", "tuning", "parallel vias added per trunk via (0-4)"},
    {"TRUNK_VIA_FACTOR", "tuning", "via cost factor for trunks in the planner"},
    {"PLAN_FROM_ESCAPES", "experiment", "0: plan from pad centres instead of escape vias"},
    {"CLUSTER_SOLVER", "experiment", "0: greedy slot assignment instead of the slot solver"},
    {"CLUSTER_ROTATE", "experiment", "1: try each owner rotation before placing its cluster"},
    {"CLUSTER_OVERHANG", "experiment", "allow corner overhang slots (with CLUSTER_ROTATE)"},
    {"CLUSTER_RING_FIXED", "experiment", "fixed ring instead of one sized by the owner's passives"},
    {"CLUSTER_LINK_EXEMPT", "experiment", "exempt linked members from the crossing rule"},
    {"DECOUPLE_ORDER_OLD", "experiment", "pre-fix decoupling order (A/B)"},
    {"RAIL_COST", "experiment", "1: planner prices trunk-net steps by resistance and necks only where the wide class is blocked"},
    {"RAIL_ORDERS", "experiment", "planner tries this many net orders and keeps the cheapest plan"},
    {"RAIL_BEND_NM", "experiment", "planner cost of a bend of a trunk-net path, as a length in nm"},
    {"RAIL_LIGHT_PADS", "experiment", "design pads whose connections the planner lays in the narrow class, comma separated"},
    {"RAIL_BODY_PCT", "experiment", "planner cost of a trunk step under a component body, percent; steps inside the net's own pads cost 25 %"},
    {"RAIL_ROOT", "experiment", "1: planner grows each trunk net with an entry pin from its branch root"},
    {"RAIL_PAD_ACCESS", "experiment", "1: planner access nodes along the edges of trunk pads at least the preferred width wide"},
    {"POLISH_RAILS", "experiment", "1: polish shifts power tracks before narrowing them, gives each obstacle one neck and tidies joints"},
    {"CLUSTER_TRACE", "trace", "reference of an owner whose cell and slot decisions are printed"},
    {"ROUTE_TRACE", "trace", "net whose routing decisions are printed"},
    {"PAIR_TRACE", "trace", "pair whose routing decisions are printed"},
    {"STITCH_TRACE", "trace", "print why trunk vias were or were not stitched"},
};

struct Options {
  std::mutex guard;
  std::map<std::string, std::string> values;
};
inline Options &options() {
  static Options store;
  return store;
}
// Changes whenever a compiled design is opened or closed. Caches of per-design tables derived from an option
// (net_via, cost_areas, net_layer_scales, the layout profile) are valid only for the generation they were built
// in: a design's address can be reused by the next design opened in the same process, so the address alone
// does not tell two designs apart, and a case would see the tables of the case that ran before it.
inline std::atomic<uint64_t> &design_generation() {
  static std::atomic<uint64_t> generation{0};
  return generation;
}
inline const OptionInfo *option_info(const std::string &name) {
  for (const auto &info : option_table)
    if (name == info.name)
      return &info;
  return nullptr;
}
// The value of an option, or nullptr when it is not set. The pointer stays valid until that option is
// set again. Takes the name without any prefix: pcbdc::option("ROUTE_LAYER").
inline const char *option(const char *name) {
  auto &store = options();
  std::lock_guard<std::mutex> lock(store.guard);
  const auto it = store.values.find(name);
  return it == store.values.end() ? nullptr : it->second.c_str();
}
} // namespace pcbdc
