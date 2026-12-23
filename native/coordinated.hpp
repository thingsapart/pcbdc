// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// The coordinated planner: exact alternatives per connection, and a negotiation over them.
//
// Not a standalone header. global.cpp includes it after GlobalPlanner and channels.hpp. The
// planner owns a GlobalPlanner (`base`) and reuses its grid, terminals and topology, and it asks
// the router's exact geometry tests through PlanGeometry (engine.hpp). In the middle of
// struct Planner it includes coordinated_corridors.hpp, which holds three more member functions.
//
// Where the grid planner picks one coarse path per connection, this planner builds for each task
// (one connection, one whole net tree, or a bundle of parallel connections of an interface)
// several alternatives made of exact copper, each tested against the board. negotiate() then
// selects one alternative per task so that the selected copper is mutually legal, pricing the
// space that tasks compete for and generating new alternatives around conflicts. publish()
// writes the admitted selection into the GlobalState as exact allocations and guides.
//
// Parts, in order:
//   1. Data: Branch, Alternative, Task, MapCell
//   2. struct Planner:
//        state and small helpers (check, root, join, snap, endpoint, axis)
//        topology: tasks from interfaces, net trees and plane gaps
//        exact copper and conflict tests (copper, conflicts, index_alternative, ports, finish, add_path)
//        proposals (single, tree_ports, channel_alternative, channel_prices, make_tree_pattern,
//          tree_pattern, bundle)
//        maps: demand and capacity per bin
//        selection (alternatives_conflict, conflicts; coordinated_corridors.hpp; admit and its
//          helpers path_packet, forest_packet, accepted_occupancy, compatible_branches)
//        negotiate, publish, run
namespace pcbdc::native {
namespace coordinated {
constexpr uint32_t absent = UINT32_MAX;
std::string quoted(const std::string &value) {
  std::ostringstream out;
  out << '"';
  for (unsigned char c : value) {
    if (c == '"' || c == '\\')
      out << '\\' << c;
    else if (c < 32)
      out << "\\u" << std::hex << std::setw(4) << std::setfill('0') << int(c)
          << std::dec;
    else
      out << c;
  }
  out << '"';
  return out.str();
}
struct ScopedSeconds {
  double &value;
  Clock::time_point started = Clock::now();
  ~ScopedSeconds() {
    value += std::chrono::duration<double>(Clock::now() - started).count();
  }
};
// ---- Part 1: data ----
// Branch: one connection to make (pads a and b of a net, or a plane tap). Alternative: one way
// to make all branches of a task, as exact copper with a spatial index for conflict tests.
// Task: the unit of negotiation, with its branches and the alternatives proposed so far.
struct Branch {
  uint32_t net, a, b, tap = absent;
};
struct Alternative {
  struct SpatialNode {
    Bounds bounds;
    uint32_t layers = 0, first = 0, count = 0;
    uint32_t left = absent, right = absent;
  };
  std::vector<ExactAllocation> paths;
  std::vector<pcbdc_copper> copper;
  Bounds bounds{coordinate_limit, coordinate_limit, -coordinate_limit,
                -coordinate_limit};
  double length = 0;
  uint32_t layer = 0, vias = 0;
  int64_t corridor = 0, spacing = 0;
  std::string pattern;
  std::vector<uint32_t> bins;
  std::vector<std::pair<uint32_t, uint32_t>> net_bins;
  std::vector<uint32_t> spatial_order;
  std::vector<SpatialNode> spatial;
  uint32_t root_pad = absent;
  std::vector<uint32_t> attached_groups;
  std::vector<uint32_t> path_parents;
  // Sub-alternatives (one path, or a rooted subset of paths) cached for admit(), which asks
  // about the same subsets many times. Valid until finish() is called again.
  mutable std::vector<std::shared_ptr<const Alternative>> path_packets;
  mutable std::map<std::vector<uint8_t>,std::shared_ptr<const Alternative>> forest_packets;
};
struct Task {
  std::string name;
  int32_t priority = 0;
  std::vector<Branch> branches;
  std::vector<Alternative> alternatives;
  uint32_t source_axis = 0, destination_axis = 1;
  uint64_t tested = 0, static_rejections = 0, coupling_rejections = 0;
  uint64_t joint_nodes = 0, joint_budget_hits = 0;
  bool bundle = false, fill_dependent = false;
  bool net_tree = false, static_channel_done = false;
  std::vector<std::vector<uint32_t>> tree_nodes;
  std::vector<uint32_t> checked_source_group, checked_target_group;
  Alternative partial;
  std::vector<RoutePoint> rejected;
  std::string rejection_reason;
  std::vector<std::string> channel_trials;
};
struct MapCell {
  double h = 0, v = 0;
};
// ---- Part 2: Planner ----
struct Planner {
  // ---- State and small helpers ----
  GlobalPlanner base;
  Candidate &candidate;
  std::unique_ptr<PlanGeometry> geometry;
  std::vector<Task> tasks;
  std::vector<int32_t> selected, best;
  std::vector<uint32_t> parent, history;
  std::vector<std::string> iterations, iteration_summaries, interfaces, corridor_diagnostics;
  // 0: complete diagnostics, 1: final view, 2: summary only. No planning decisions use this.
  uint32_t diagnostic_mode = 0;
  std::vector<int32_t> last_selection;
  std::vector<MapCell> rudy;
  std::vector<uint32_t> capacity_h, capacity_v;
  uint32_t mx = 0, my = 0;
  int64_t bin = 2'000'000;
  struct PairKey {
    uint64_t a, b;
    bool operator==(const PairKey &) const = default;
  };
  struct PairHash {
    size_t operator()(PairKey v) const {
      return size_t(v.a * 0x9e3779b97f4a7c15ULL) ^ size_t(v.b + (v.a >> 29));
    }
  };
  std::unordered_map<PairKey, bool, PairHash> conflict_cache;
  uint64_t conflict_cache_hits = 0, conflict_cache_misses = 0;
  uint64_t proposals = 0, pair_tests = 0;
  uint64_t packet_cache_hits=0,packet_cache_misses=0,packet_cache_payload_bytes=0;
  double admission_s=0,compatible_branches_s=0;
  double maps_s = 0, proposals_s = 0, negotiation_s = 0;
  double tree_patterns_s = 0;
  double bundle_resources_s = 0, bundle_search_s = 0, joint_corridors_s = 0,
         adaptive_patterns_s = 0;
  std::string termination = "iteration-limit";
  bool retain = false;
  bool negotiated_channels = false;
  PlanningSeed seed;
  std::shared_ptr<const ChannelResources> channels;
  std::unique_ptr<channel::Footprints> channel_footprints;
  std::unique_ptr<channel::Scene> channel_scene;
  std::unique_ptr<channel::Scene> fixed_channel_scene;
  std::unique_ptr<channel::Scene> admitted_channel_scene;
  std::vector<uint32_t> price_marks;
  uint32_t price_generation = 0;
  std::map<std::tuple<uint32_t, uint32_t, uint32_t>,
           std::shared_ptr<channel::Query::Graph>>
      channel_graphs;
  uint64_t channel_graph_reuses = 0;
  struct Envelope {
    std::shared_ptr<GlobalResources> resources;
    std::shared_ptr<ChannelResources> channels;
    std::unique_ptr<channel::Footprints> footprints;
    std::unique_ptr<channel::Scene> scene;
  };
  std::map<std::pair<int64_t, int64_t>, std::unique_ptr<Envelope>> envelopes;
  uint64_t joint_corridor_trials = 0, joint_corridor_commits = 0;
  uint64_t adaptive_pattern_trials = 0, adaptive_pattern_paths = 0;
  std::map<std::vector<uint32_t>, std::vector<RoutePoint>> spine_cache;
  std::map<uint32_t, Branch> corridor_branches;
  Branch corridor_branch(uint32_t id) const {
    auto found=corridor_branches.find(id);
    return found==corridor_branches.end()?tasks[id].branches.front():found->second;
  }
  uint64_t spine_cache_hits = 0, envelope_payload_bytes = 0;
  uint32_t checked_plane_bridge_tasks = 0;
  std::string checked_plane_feedback = "no-current-checked-source",
              checked_plane_board_sha256;
  uint64_t channel_work_limits = 0;
  uint64_t channel_queries = 0, channel_expansions = 0, channel_labels = 0,
           channel_paths = 0;
  double channel_resources_s = 0, channel_search_s = 0, channel_overlay_s = 0;
  bool channel_shared = false;
  double channel_filter_s = 0, channel_access_s = 0, channel_connectivity_s = 0,
         channel_astar_s = 0, channel_viasites_s = 0;
  explicit Planner(Candidate &c, pcbdc_global_options o, bool incremental = false,
                   bool negotiated = false, uint32_t diagnostics = 0)
      : base(c, o), candidate(c), diagnostic_mode(diagnostics), retain(incremental),
        negotiated_channels(negotiated) {}
  const GlobalResources &r() const { return *base.resources; }
  auto d() const { return candidate.db->design; }
  void check() {
    if (Clock::now() >= base.deadline) {
      termination = "deadline";
      throw PlanGeometryStop();
    }
    if (proposals + channel_expansions >=
        base.state->options.expansion_budget) {
      termination = "proposal-budget";
      throw PlanGeometryStop();
    }
  }
  uint32_t root(uint32_t p) {
    while (parent[p] != p) {
      parent[p] = parent[parent[p]];
      p = parent[p];
    }
    return p;
  }
  bool join(uint32_t a, uint32_t b) {
    a = root(a);
    b = root(b);
    if (a == b)
      return false;
    parent[b] = a;
    return true;
  }
  pcbdc_point transformed(pcbdc_point p, uint32_t axis) const {
    return axis ? pcbdc_point{p.y, p.x} : p;
  }
  int64_t snap(int64_t value) const {
    return std::llround(double(value) / r().pitch) * r().pitch;
  }
  uint32_t endpoint(uint32_t component, uint32_t net) const {
    auto c = d()->components()->Get(component);
    for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count(); ++p)
      if (d()->pads()->Get(p)->net() == int32_t(net))
        return p;
    throw std::runtime_error("Validated interface endpoint disappeared");
  }
  uint32_t axis(const std::vector<Branch> &branches, bool destination) const {
    Bounds b{coordinate_limit, coordinate_limit, -coordinate_limit,
             -coordinate_limit};
    for (auto v : branches) {
      auto p = candidate.pad(destination ? v.b : v.a);
      b.x1 = std::min(b.x1, p.x);
      b.x2 = std::max(b.x2, p.x);
      b.y1 = std::min(b.y1, p.y);
      b.y2 = std::max(b.y2, p.y);
    }
    return b.y2 - b.y1 > b.x2 - b.x1;
  }
  // ---- Topology ----
  // Builds the tasks. Connections of a declared interface between two components become one
  // bundle per group of pins that can run in parallel; the remaining terminals of every net are
  // completed by spanning-tree edges; gaps that a filled plane may leave become tasks too.
  void topology() {
    auto started = Clock::now();
    parent.resize(d()->pads()->size());
    std::iota(parent.begin(), parent.end(), 0);
    if (retain)
      for (const auto &group : seed.groups)
        for (auto pad : group)
          join(group.front(), pad);
    if (auto input = d()->interfaces())
      for (auto iface : *input) {
        std::vector<Branch> members;
        for (auto n : *iface->nets()) {
          if (base.state->nets[n].plane)
            continue;
          auto a = endpoint(iface->source(), n),
               b = endpoint(iface->destination(), n);
          if (join(a, b))
            members.push_back({n, a, b});
        }
        if (members.empty())
          continue;
        auto sa = axis(members, false), da = axis(members, true);
        std::sort(members.begin(), members.end(), [&](auto a, auto b) {
          auto x = transformed(candidate.pad(a.a), sa),
               y = transformed(candidate.pad(b.a), sa);
          return std::tie(x.x, x.y, a.net) < std::tie(y.x, y.y, b.net);
        });
        // Partition a physical pin permutation into order-compatible strands.
        // This changes layers/corridors, never the terminal-to-net binding.
        auto partition = [&](int direction) {
          std::vector<std::vector<Branch>> groups;
          for (auto branch : members) {
            auto at = transformed(candidate.pad(branch.b), da).x;
            size_t chosen = groups.size();
            int64_t nearest = coordinate_limit;
            for (size_t i = 0; i < groups.size(); ++i) {
              auto previous =
                  transformed(candidate.pad(groups[i].back().b), da).x;
              if (direction * (at - previous) >= 0 &&
                  std::abs(at - previous) < nearest) {
                chosen = i;
                nearest = std::abs(at - previous);
              }
            }
            if (chosen == groups.size())
              groups.emplace_back();
            groups[chosen].push_back(branch);
          }
          return groups;
        };
        auto groups = partition(1), reversed = partition(-1);
        if (reversed.size() < groups.size())
          groups = std::move(reversed);
        std::ostringstream record;
        record << "{\"name\":" << quoted(iface->name()->str())
               << ",\"source_axis\":" << sa << ",\"destination_axis\":" << da
               << ",\"source_order\":[";
        for (size_t i = 0; i < members.size(); ++i) {
          if (i)
            record << ',';
          record << members[i].net;
        }
        record << "],\"destination_order\":[";
        auto dest = members;
        std::sort(dest.begin(), dest.end(), [&](auto a, auto b) {
          return transformed(candidate.pad(a.b), da).x <
                 transformed(candidate.pad(b.b), da).x;
        });
        for (size_t i = 0; i < dest.size(); ++i) {
          if (i)
            record << ',';
          record << dest[i].net;
        }
        record << "],\"strands\":[";
        for (size_t i = 0; i < groups.size(); ++i) {
          if (i)
            record << ',';
          record << tasks.size();
          Task task;
          task.name = iface->name()->str() + "/strand-" + std::to_string(i);
          task.branches = groups[i];
          task.bundle = groups[i].size() > 1;
          task.source_axis = sa;
          task.destination_axis = da;
          tasks.push_back(std::move(task));
        }
        record << "],\"pin_swaps\":false}";
        interfaces.push_back(record.str());
      }
    // After committing logical interface edges, complete every non-plane net's
    // terminal tree with Kruskal edges. Fanout pads and duplicate physical pads
    // remain explicit obligations instead of disappearing inside a bundle.
    for (uint32_t n = 0; n < base.state->nets.size(); ++n) {
      if (base.state->nets[n].plane)
        continue;
      std::vector<std::tuple<int64_t, uint32_t, uint32_t>> edges;
      auto &pins = base.state->nets[n].terminal_pads;
      std::map<uint32_t, std::vector<uint32_t>> components;
      if (negotiated_channels)
        for (auto pad : pins)
          components[root(pad)].push_back(pad);
      Task tree;
      tree.net_tree = negotiated_channels && components.size() > 2;
      tree.name = "tree/" + d()->nets()->Get(n)->name()->str();
      if (tree.net_tree)
        for (auto &[component, pads] : components) {
          (void)component;
          tree.tree_nodes.push_back(pads);
        }
      for (size_t i = 0; i < pins.size(); ++i)
        for (size_t j = 0; j < i; ++j) {
          auto a = candidate.pad(pins[i]), b = candidate.pad(pins[j]);
          edges.emplace_back(std::abs(a.x - b.x) + std::abs(a.y - b.y), pins[i],
                             pins[j]);
        }
      std::sort(edges.begin(), edges.end());
      for (auto [length, a, b] : edges) {
        (void)length;
        if (join(a, b)) {
          if (tree.net_tree) {
            tree.branches.push_back({n, a, b});
            continue;
          }
          Task task;
          task.name = "net/" + d()->nets()->Get(n)->name()->str();
          task.branches.push_back({n, a, b});
          tasks.push_back(std::move(task));
        }
      }
      if (tree.net_tree && !tree.branches.empty())
        tasks.push_back(std::move(tree));
    }
    for (uint32_t i = 0; i < base.state->taps.size(); ++i) {
      auto &tap = base.state->taps[i];
      if (tap.direct || (retain && seed.plane_access[tap.pad]))
        continue;
      tap.planned = false;
      Task task;
      task.name = "tap/" + d()->pads()->Get(tap.pad)->identity()->str();
      task.branches.push_back({tap.net, tap.pad, absent, i});
      tasks.push_back(std::move(task));
    }
    // A tap shows only that a pad reaches its plane layer. The filled plane, as checked
    // externally, can still be cut into islands; each such gap becomes a task of its own.
    // A check made before the copper changed is not used.
    if (retain && candidate.repair_contract &&
        candidate.repair_contract->source_physical_digest ==
            seed.physical_digest) {
      checked_plane_feedback = "current-checked-partitions";
      checked_plane_board_sha256 = candidate.repair_contract->board_sha256;
      for (uint32_t net = 0; net < base.state->nets.size(); ++net) {
        if (!base.state->nets[net].plane)
          continue;
        std::vector<std::vector<uint32_t>> groups;
        for (const auto &group : candidate.repair_contract->groups)
          if (d()->pads()->Get(group.front())->net() == int32_t(net))
            groups.push_back(group);
        std::sort(groups.begin(), groups.end(),
                  [](const auto &a, const auto &b) {
                    return a.size() != b.size() ? a.size() > b.size() : a < b;
                  });
        if (groups.size() < 2)
          continue;
        std::vector<uint8_t> joined(groups.size());
        joined[0] = 1;
        for (size_t edge = 1; edge < groups.size(); ++edge) {
          std::tuple<int64_t, uint32_t, uint32_t, size_t, size_t> best_edge{
              INT64_MAX, 0, 0, 0, 0};
          for (size_t from = 0; from < groups.size(); ++from)
            if (joined[from])
              for (size_t to = 0; to < groups.size(); ++to)
                if (!joined[to])
                  for (auto a : groups[from])
                    for (auto b : groups[to]) {
                      auto p = candidate.pad(a), q = candidate.pad(b);
                      auto choice =
                          std::tuple{std::abs(p.x - q.x) + std::abs(p.y - q.y),
                                     a, b, from, to};
                      if (choice < best_edge)
                        best_edge = choice;
                    }
          auto [distance, a, b, from, to] = best_edge;
          (void)distance;
          Task task;
          task.name =
              "checked-plane-island/" + d()->nets()->Get(net)->name()->str();
          task.branches.push_back({net, a, b});
          task.fill_dependent = true;
          // Both groups come from the checked board itself, never from a bridge that an
          // earlier plan proposed but that was not laid.
          task.checked_source_group = groups[from];
          task.checked_target_group = groups[to];
          tasks.push_back(std::move(task));
          ++checked_plane_bridge_tasks;
          joined[to] = 1;
        }
      }
    }
    for (auto &task : tasks) {
      if (!task.branches.empty()) task.priority = d()->nets()->Get(task.branches.front().net)->priority();
      for (const auto &branch : task.branches)
        task.priority = std::max(task.priority, d()->nets()->Get(branch.net)->priority());
    }
    selected.assign(tasks.size(), -1);
    best = selected;
    base.state->topology_s += base.since(started);
  }
  // ---- Exact copper and conflict tests ----
  // copper() turns a path into tracks and vias at the net's width; conflicts() and the indexed
  // variants test two sets of copper with the router's clearance rule; ports() lists exits of
  // a pad; finish() computes an alternative's copper, bounds, bins and spatial index; add_path()
  // appends one tested path to an alternative.
  std::vector<pcbdc_copper> copper(const std::vector<RoutePoint> &path,
                                uint32_t net) const {
    std::vector<pcbdc_copper> result;
    const auto rules = d()->rules();
    uint32_t full = d()->layers()->size() == 32
                        ? UINT32_MAX
                        : (uint32_t(1) << d()->layers()->size()) - 1;
    for (size_t i = 1; i < path.size(); ++i) {
      auto a = path[i - 1], b = path[i];
      bool via = a.layer != b.layer;
      if (!via && a.point.x == b.point.x && a.point.y == b.point.y)
        continue;
      require(!via || (a.point.x == b.point.x && a.point.y == b.point.y),
              "Non-coincident planned transition");
      result.push_back(
          {a.point.x, a.point.y, b.point.x, b.point.y,
           via ? rules->via_diameter_nm() : d()->nets()->Get(net)->width_nm(),
           via ? rules->via_drill_nm() : 0, int32_t(net),
           via ? full : uint32_t(1) << a.layer});
    }
    return result;
  }
  bool conflicts(const std::vector<pcbdc_copper> &a,
                 const std::vector<pcbdc_copper> &b) {
    for (const auto &x : a)
      for (const auto &y : b) {
        ++pair_tests;
        if (copper_conflict(*candidate.db, x, y))
          return true;
      }
    return false;
  }
  Bounds spatial_bounds(const pcbdc_copper &m) const {
    const auto rules = d()->rules();
    const auto radius = (m.width_nm + 1) / 2 +
        std::max({d()->nets()->Get(uint32_t(m.net))->clearance_nm(),
                  rules->hole_clearance_nm(), rules->pad_hole_clearance_nm()}) + 2;
    return {std::min(m.x1, m.x2) - radius, std::min(m.y1, m.y2) - radius,
            std::max(m.x1, m.x2) + radius, std::max(m.y1, m.y2) + radius};
  }
  uint32_t index_alternative(Alternative &a, uint32_t first, uint32_t count) const {
    const auto id = uint32_t(a.spatial.size());
    a.spatial.emplace_back();
    Bounds bounds;
    uint32_t layers = 0;
    for (uint32_t i = first; i < first + count; ++i) {
      const auto &m = a.copper[a.spatial_order[i]];
      bounds.merge(spatial_bounds(m));
      layers |= m.layers;
    }
    a.spatial[id].bounds = bounds;
    a.spatial[id].layers = layers;
    a.spatial[id].first = first;
    a.spatial[id].count = count;
    if (count > 4) {
      const auto middle = first + count / 2;
      const bool x = bounds.x2 - bounds.x1 > bounds.y2 - bounds.y1;
      std::nth_element(a.spatial_order.begin() + first,
          a.spatial_order.begin() + middle,
          a.spatial_order.begin() + first + count, [&](auto i, auto j) {
            const auto &u = a.copper[i], &v = a.copper[j];
            const auto p = x ? u.x1 + u.x2 : u.y1 + u.y2;
            const auto q = x ? v.x1 + v.x2 : v.y1 + v.y2;
            return std::tie(p, i) < std::tie(q, j);
          });
      const auto left = index_alternative(a, first, middle - first);
      const auto right = index_alternative(a, middle, first + count - middle);
      a.spatial[id].left = left;
      a.spatial[id].right = right;
    }
    return id;
  }
  bool indexed_conflicts(const Alternative &a, uint32_t ai,
                         const Alternative &b, uint32_t bi) {
    const auto &x = a.spatial[ai], &y = b.spatial[bi];
    if (!(x.layers & y.layers) || !x.bounds.meets(y.bounds))
      return false;
    if (x.left == absent && y.left == absent) {
      for (uint32_t i = x.first; i < x.first + x.count; ++i)
        for (uint32_t j = y.first; j < y.first + y.count; ++j) {
          ++pair_tests;
          if (copper_conflict(*candidate.db, a.copper[a.spatial_order[i]],
                              b.copper[b.spatial_order[j]]))
            return true;
        }
      return false;
    }
    if (x.left != absent && (y.left == absent || x.count >= y.count))
      return indexed_conflicts(a, x.left, b, bi) ||
             indexed_conflicts(a, x.right, b, bi);
    return indexed_conflicts(a, ai, b, y.left) ||
           indexed_conflicts(a, ai, b, y.right);
  }
  bool metal_indexed_conflict(const pcbdc_copper &metal, const Bounds &bounds,
                             const Alternative &other, uint32_t node) {
    const auto &entry = other.spatial[node];
    if (!(metal.layers & entry.layers) || !bounds.meets(entry.bounds))
      return false;
    if (entry.left != absent)
      return metal_indexed_conflict(metal, bounds, other, entry.left) ||
             metal_indexed_conflict(metal, bounds, other, entry.right);
    for (uint32_t i = entry.first; i < entry.first + entry.count; ++i) {
      ++pair_tests;
      if (copper_conflict(*candidate.db, metal, other.copper[other.spatial_order[i]]))
        return true;
    }
    return false;
  }
  std::vector<std::vector<RoutePoint>>
  ports(uint32_t pad, uint32_t layer, pcbdc_point toward, size_t limit = 4) {
    auto result = geometry->ports(pad, layer);
    auto cost = [&](const auto &p) {
      auto at = p.back().point;
      return std::hypot(double(at.x - toward.x), double(at.y - toward.y)) +
             double(p.size() > 2 ? 2'000'000 : 0);
    };
    std::stable_sort(
        result.begin(), result.end(),
        [&](const auto &a, const auto &b) { return cost(a) < cost(b); });
    if (result.size() > limit)
      result.resize(limit);
    return result;
  }
  uint32_t map_index(int64_t x, int64_t y, uint32_t layer_index) const {
    auto xx = std::clamp<int64_t>((x - r().x0) / bin, 0, mx - 1),
         yy = std::clamp<int64_t>((y - r().y0) / bin, 0, my - 1);
    return (layer_index * my + uint32_t(yy)) * mx + uint32_t(xx);
  }
  void finish(Alternative &a) const {
    a.path_packets.clear();
    a.forest_packets.clear();
    a.bounds = {coordinate_limit, coordinate_limit, -coordinate_limit, -coordinate_limit};
    a.length = 0;
    a.vias = 0;
    a.bins.clear();
    a.net_bins.clear();
    for (auto c : a.copper) {
      auto radius = c.width_nm / 2 +
                    d()->nets()->Get(uint32_t(c.net))->clearance_nm() + 2;
      a.bounds.x1 = std::min(a.bounds.x1, std::min(c.x1, c.x2) - radius);
      a.bounds.y1 = std::min(a.bounds.y1, std::min(c.y1, c.y2) - radius);
      a.bounds.x2 = std::max(a.bounds.x2, std::max(c.x1, c.x2) + radius);
      a.bounds.y2 = std::max(a.bounds.y2, std::max(c.y1, c.y2) + radius);
      a.vias += c.drill_nm != 0;
      if (!c.drill_nm)
        a.length += std::hypot(double(c.x2 - c.x1), double(c.y2 - c.y1));
      auto samples = std::max<int64_t>(
          1, (std::max(std::abs(c.x2 - c.x1), std::abs(c.y2 - c.y1)) + bin / 2 -
              1) /
                 (bin / 2));
      for (int64_t i = 0; i <= samples; ++i)
        for (uint32_t l = 0; l < r().layers.size(); ++l)
          if (c.layers & (uint32_t(1) << r().layers[l]))
          {
            const auto bin_index = map_index(c.x1 + (c.x2 - c.x1) * i / samples,
                                            c.y1 + (c.y2 - c.y1) * i / samples, l);
            a.bins.push_back(bin_index);
            a.net_bins.push_back({uint32_t(c.net), bin_index});
          }
    }
    std::sort(a.bins.begin(), a.bins.end());
    a.bins.erase(std::unique(a.bins.begin(), a.bins.end()), a.bins.end());
    std::sort(a.net_bins.begin(), a.net_bins.end());
    a.net_bins.erase(std::unique(a.net_bins.begin(), a.net_bins.end()), a.net_bins.end());
    a.spatial_order.resize(a.copper.size());
    std::iota(a.spatial_order.begin(), a.spatial_order.end(), 0);
    a.spatial.clear();
    require(a.path_parents.empty() || a.path_parents.size() == a.paths.size(),
            "Tree dependency coverage mismatch");
    for (size_t i=0; i<a.path_parents.size(); ++i)
      require(a.path_parents[i] == absent || a.path_parents[i] < i,
              "Tree path dependency is not an earlier rooted branch");
    if (!a.copper.empty())
      index_alternative(a, 0, uint32_t(a.copper.size()));
  }
  bool add_path(Task &task, Alternative &alternative, const Branch &branch,
                std::vector<RoutePoint> path, uint32_t task_id) {
    check();
    ++proposals;
    ++task.tested;
    path = compact_path(path);
    auto metal = copper(path, branch.net);
    if (!geometry->legal(metal)) {
      ++task.static_rejections;
      if (task.bundle &&
          alternative.paths.size() >= task.partial.paths.size()) {
        task.partial = alternative;
        task.rejected = path;
        task.rejection_reason = "static-geometry";
      }
      return false;
    }
    if (conflicts(metal, alternative.copper)) {
      ++task.coupling_rejections;
      if (task.bundle &&
          alternative.paths.size() >= task.partial.paths.size()) {
        task.partial = alternative;
        task.rejected = path;
        task.rejection_reason = "allocated-members";
      }
      return false;
    }
    alternative.copper.insert(alternative.copper.end(), metal.begin(),
                              metal.end());
    alternative.paths.push_back(
        {task_id, branch.net, branch.a, branch.b, std::move(path)});
    return true;
  }
  // ---- Proposals ----
  // Each function adds alternatives to one task: single() for one connection (L, then shifted
  // Z shapes between port pairs); channel_alternative() by a search through the channel graph
  // around the copper selected so far; make_tree_pattern()/tree_pattern() for a whole net tree;
  // bundle() for parallel connections of an interface that share a trunk.
  void single(uint32_t id) {
    auto &task = tasks[id];
    const auto branch = task.branches.front();
    if (branch.tap != absent) {
      auto &tap = base.state->taps[branch.tap];
      auto plane = d()->planes()->Get(tap.plane);
      auto all = geometry->ports(branch.a, plane->layer());
      auto outer = gg::loop(plane->outline());
      for (auto &path : all) {
        auto end = path.back().point;
        const auto radius = gg::Real(d()->rules()->via_diameter_nm()) / 2 +
                            plane->min_thickness_nm();
        if (!gg::polygon_inside(gg::point(end), outer))
          continue;
        bool inside = true;
        for (size_t e = 0; e < outer.size(); ++e)
          if (gg::point_segment(gg::point(end), outer[e],
                                outer[(e + 1) % outer.size()]) <
              radius * radius)
            inside = false;
        for (auto hole : *plane->holes())
          if (gg::polygon_distance(gg::point(end), gg::point(end),
                                   gg::loop(hole)) < radius * radius)
            inside = false;
        if (!inside)
          continue;
        Alternative alternative;
        alternative.layer = plane->layer();
        alternative.pattern = "plane-port";
        if (add_path(task, alternative, branch, path, id)) {
          finish(alternative);
          task.alternatives.push_back(std::move(alternative));
        }
        if (task.alternatives.size() >= 16)
          break;
      }
      return;
    }
    auto a = candidate.pad(branch.a), b = candidate.pad(branch.b);
    auto allowed = d()->nets()->Get(branch.net)->allowed_layers();
    for (auto layer : r().layers)
      if (allowed & (uint32_t(1) << layer)) {
        auto ap = ports(branch.a, layer, b), bp = ports(branch.b, layer, a);
        const size_t before = task.alternatives.size();
        // First cheap L shapes, then Z shapes with a shifted middle segment. Each port
        // pair brings the via sites its ports exclude. No track capacity is counted on the
        // fine grid; every shape is tested exactly.
        for (int pattern = 0;
             pattern < 14 && task.alternatives.size() < before + 3; ++pattern) {
          bool added = false;
          for (const auto &x : ap) {
            for (const auto &y : bp) {
              auto s = x.back().point, t = y.back().point;
              std::vector<pcbdc_point> middle;
              int64_t shift = pattern >= 4
                                  ? ((pattern - 4) / 2 + 1) * 2'000'000 *
                                        (pattern % 2 ? 1 : -1)
                                  : 0;
              if (pattern == 0)
                middle = {{s.x, t.y}};
              else if (pattern == 1)
                middle = {{t.x, s.y}};
              else if (pattern == 2 || (pattern >= 4 && pattern % 4 < 2)) {
                auto at = snap((s.x + t.x) / 2 + shift);
                middle = {{at, s.y}, {at, t.y}};
              } else {
                auto at = snap((s.y + t.y) / 2 + shift);
                middle = {{s.x, at}, {t.x, at}};
              }
              std::vector<RoutePoint> path = x;
              for (auto p : middle)
                path.push_back({p, layer});
              for (auto it = y.rbegin(); it != y.rend(); ++it)
                path.push_back(*it);
              Alternative alternative;
              alternative.layer = layer;
              alternative.pattern = pattern < 2 ? "L" : "Z";
              alternative.corridor = shift;
              if (add_path(task, alternative, branch, std::move(path), id)) {
                finish(alternative);
                task.alternatives.push_back(std::move(alternative));
                added = true;
                break;
              }
            }
            if (added)
              break;
          }
        }
      }
  }
  std::vector<channel::Port>
  tree_ports(uint32_t pad, pcbdc_point toward,
             const std::vector<uint32_t> *checked_group = nullptr) {
    std::vector<channel::Port> result;
    auto net = uint32_t(d()->pads()->Get(pad)->net());
    auto allowed = d()->nets()->Get(net)->allowed_layers();
    std::vector<uint32_t> group =
        checked_group ? *checked_group : std::vector<uint32_t>{pad};
    if (retain && !checked_group)
      for (const auto &pins : seed.groups)
        if (std::find(pins.begin(), pins.end(), pad) != pins.end()) {
          group = pins;
          break;
        }
    // Exact retained-tree points are eligible only in this audited component.
    // They do not reference another task's uncommitted copper.
    if (retain) {
      struct Anchor {
        double distance;
        uint32_t witness;
        RoutePoint point;
      };
      std::vector<Anchor> anchors;
      for (const auto &item : seed.tree_copper)
        if (item.copper.net == int32_t(net) &&
            std::find(group.begin(), group.end(), item.pad) != group.end()) {
          const auto &c = item.copper;
          long double dx = c.x2 - c.x1, dy = c.y2 - c.y1,
                      length = dx * dx + dy * dy;
          auto t = length ? std::clamp(((toward.x - c.x1) * dx +
                                        (toward.y - c.y1) * dy) /
                                           length,
                                       (long double)0, (long double)1)
                          : 0;
          pcbdc_point project{std::llround(c.x1 + t * dx),
                           std::llround(c.y1 + t * dy)};
          for (auto at : {project, pcbdc_point{c.x1, c.y1}, pcbdc_point{c.x2, c.y2}})
            for (auto layer : r().layers)
              if (c.layers & allowed & (uint32_t(1) << layer))
                anchors.push_back({double(std::abs(at.x - toward.x) +
                                          std::abs(at.y - toward.y)),
                                   item.pad,
                                   {at, layer}});
        }
      std::sort(anchors.begin(), anchors.end(),
                [](const auto &a, const auto &b) {
                  return std::tie(a.distance, a.point.layer, a.point.point.x,
                                  a.point.point.y) <
                         std::tie(b.distance, b.point.layer, b.point.point.x,
                                  b.point.point.y);
                });
      std::set<std::tuple<int64_t, int64_t, uint32_t>> seen;
      std::vector<uint32_t> per_layer(d()->layers()->size());
      for (auto a : anchors)
        if (per_layer[a.point.layer] < 12 &&
            seen.insert({a.point.point.x, a.point.point.y, a.point.layer})
                .second) {
          ++per_layer[a.point.layer];
          result.push_back({a.witness, {a.point}});
        }
    }
    std::sort(group.begin(), group.end(), [&](auto a, auto b) {
      auto p = candidate.pad(a), q = candidate.pad(b);
      return std::abs(p.x - toward.x) + std::abs(p.y - toward.y) <
             std::abs(q.x - toward.x) + std::abs(q.y - toward.y);
    });
    // Keep package access on each signal layer alongside the nearest affiliated
    // tree anchors. Sampling is reported; a miss is not an infeasibility proof.
    for (size_t i = 0; i < std::min<size_t>(group.size(), 4); ++i)
      for (auto layer : r().layers)
        if (allowed & (uint32_t(1) << layer)) {
          // Pattern loops independently bound their cheap port combinations.
          // A channel search must also see exits facing away from its target;
          // distance-ranked truncation can discard every usable departure.
          auto choices = ports(group[i], layer, toward,
                               negotiated_channels ? SIZE_MAX : 8);
          for (auto &path : choices)
            result.push_back({group[i], std::move(path)});
        }
    return result;
  }
  bool channel_alternative(uint32_t id, const std::vector<pcbdc_copper> &extra,
                           uint32_t iteration) {
    auto &task = tasks[id];
    if (task.bundle || task.branches.size() != 1 ||
        task.branches.front().tap != absent)
      return false;
    const bool fixed_search = negotiated_channels && extra.empty();
    if (fixed_search && task.static_channel_done)
      return false;
    if (fixed_search)
      task.static_channel_done = true;
    check();
    auto started = Clock::now();
    const auto occupancy = negotiated_channels && !fixed_search
                               ? accepted_occupancy(id) : extra;
    geometry->overlay(fixed_search ? std::vector<pcbdc_copper>{} : occupancy);
    channel_overlay_s += base.since(started);
    auto branch = task.branches.front();
    auto a = candidate.pad(branch.a), b = candidate.pad(branch.b);
    auto sources = tree_ports(branch.a, b,
                              task.fill_dependent ? &task.checked_source_group
                                                  : nullptr),
         targets = tree_ports(branch.b, a,
                              task.fill_dependent ? &task.checked_target_group
                                                  : nullptr);
    channel_scene->set(id, {});
    started = Clock::now();
    std::shared_ptr<channel::Query::Graph> graph;
    if (extra.empty()) {
      auto key = std::tuple{r().net_class[branch.net],
                            d()->nets()->Get(branch.net)->allowed_layers(),
                            retain ? branch.net : absent};
      auto &shared = channel_graphs[key];
      if (!shared)
        shared = std::make_shared<channel::Query::Graph>();
      graph = shared;
    }
    auto routed = [&] {
      struct Timing {
        double &value;
        Clock::time_point start;
        ~Timing() {
          value += std::chrono::duration<double>(Clock::now() - start).count();
        }
      } timing{channel_search_s, started};
      channel::Query query(candidate, r(), *channels, *geometry,
                           fixed_search ? *fixed_channel_scene :
                               negotiated_channels ? *admitted_channel_scene : *channel_scene,
                           branch.net, base.deadline,
                           base.state->options.connection_expansions, graph);
      return query.route(sources, targets);
    }();
    ++channel_queries;
    channel_graph_reuses += routed.graph_reused;
    channel_work_limits += routed.work_limited;
    channel_filter_s += routed.filtering_s;
    channel_access_s += routed.access_s;
    channel_connectivity_s += routed.connectivity_s;
    channel_astar_s += routed.astar_s;
    channel_viasites_s += routed.via_sites_s;
    channel_expansions += routed.expansions;
    channel_labels += routed.labels;
    std::ostringstream trial;
    trial << "{\"iteration\":" << iteration
          << ",\"outcome\":" << quoted(routed.outcome)
          << ",\"expansions\":" << routed.expansions
          << ",\"labels\":" << routed.labels
          << ",\"source_accesses\":" << routed.source_accesses
          << ",\"target_accesses\":" << routed.target_accesses
          << ",\"access_trials\":" << routed.access_tested
          << ",\"intervals\":" << routed.filtered_intervals
          << ",\"source_ports\":" << sources.size()
          << ",\"target_ports\":" << targets.size() << '}';
    task.channel_trials.push_back(trial.str());
    bool added = false;
    if (!routed.path.empty()) {
      Alternative alternative;
      alternative.pattern = retain ? "channel-retained-tree" : "channel";
      alternative.layer = routed.path.front().layer;
      auto attachment = branch;
      attachment.a = routed.source_witness;
      attachment.b = routed.target_witness;
      if (add_path(task, alternative, attachment, std::move(routed.path), id)) {
        finish(alternative);
        task.alternatives.push_back(std::move(alternative));
        ++channel_paths;
        added = true;
      }
    }
    geometry->overlay({});
    if (selected[id] >= 0)
      channel_scene->set(id,
                         tasks[id].alternatives[size_t(selected[id])].copper);
    return added;
  }
  std::function<double(const std::vector<RoutePoint> &)>
  channel_prices(uint32_t id, uint32_t iteration) {
    const auto net = tasks[id].branches.front().net;
    const auto cells = rudy.size();
    const auto wc = r().net_class[net];
    require(cells && d()->nets()->size() <= 16'000'000 / cells,
            "Negotiated channel price memory budget exceeded");
    if (price_marks.empty())
      price_marks.resize(cells * d()->nets()->size());
    if (++price_generation == 0) {
      std::fill(price_marks.begin(), price_marks.end(), 0);
      ++price_generation;
    }
    std::vector<double> demand(cells);
    auto own = d()->nets()->Get(net);
    const auto pitch = double(own->width_nm() + own->clearance_nm());
    for (uint32_t t = 0; t < selected.size(); ++t)
      if (t != id && selected[t] >= 0)
        for (auto [other, bin_index] : tasks[t].alternatives[size_t(selected[t])].net_bins) {
          if (other == net)
            continue;
          auto &mark = price_marks[size_t(other) * cells + bin_index];
          if (mark == price_generation)
            continue;
          mark = price_generation;
          auto n = d()->nets()->Get(other);
          demand[bin_index] += double(n->width_nm() + n->clearance_nm()) / pitch;
        }
    return [this, demand = std::move(demand), wc, iteration, cells]
        (const std::vector<RoutePoint> &path) {
      double price = 0;
      auto local = [&](pcbdc_point at, uint32_t layer, bool horizontal) {
        const auto index = map_index(at.x, at.y, layer);
        const auto capacity = (horizontal ? capacity_h : capacity_v)[wc * cells + index];
        return double(iteration + 1) * 2 * demand[index] / std::max(1u, capacity) +
               (history.empty() ? 0 : double(history[index]) * 2);
      };
      for (size_t i = 1; i < path.size(); ++i) {
        auto a = path[i - 1], b = path[i];
        if (a.layer != b.layer) {
          for (uint32_t l = 0; l < r().layers.size(); ++l)
            price += 2'000'000 * std::max(local(a.point, l, true), local(a.point, l, false));
          continue;
        }
        auto found = std::find(r().layers.begin(), r().layers.end(), a.layer);
        if (found == r().layers.end())
          continue;
        const auto l = uint32_t(found - r().layers.begin());
        const auto dx = b.point.x - a.point.x, dy = b.point.y - a.point.y;
        const auto samples = std::max<int64_t>(1, (std::max(std::abs(dx), std::abs(dy)) + bin - 1) / bin);
        const auto length = std::hypot(double(dx), double(dy));
        for (int64_t s = 0; s < samples; ++s) {
          pcbdc_point at{a.point.x + dx * (2 * s + 1) / (2 * samples),
                      a.point.y + dy * (2 * s + 1) / (2 * samples)};
          price += length / double(samples) * local(at, l, std::abs(dx) >= std::abs(dy));
        }
      }
      return price;
    };
  }
  Alternative make_tree_pattern(uint32_t id, uint32_t generation,
                                const Alternative *prefix=nullptr,
                                const std::vector<pcbdc_copper> *neighbors=nullptr) {
    ScopedSeconds timing{tree_patterns_s};
    auto &task = tasks[id];
    require(task.net_tree && task.tree_nodes.size() > 2,
            "Invalid multi-terminal tree task");
    check();
    geometry->overlay({});
    const auto net = task.branches.front().net;
    const auto allowed = d()->nets()->Get(net)->allowed_layers();
    // Later sweeps search the actual competing route field. Keep the original
    // soft patterns as alternatives: failure in this hard scene is not a proof
    // that a jointly rerouted solution is impossible.
    const bool occupied_search = prefix || generation >= 2;
    struct RestoreScene {
      channel::Scene &scene;
      uint32_t id;
      std::vector<pcbdc_copper> previous;
      ~RestoreScene() { scene.set(id, previous); }
    } restore{*channel_scene, id, selected[id] < 0 ? std::vector<pcbdc_copper>{}
                    : task.alternatives[size_t(selected[id])].copper};
    channel_scene->set(id, {});
    const auto foreign_copper = neighbors ? *neighbors :
        occupied_search ? accepted_occupancy(id) : std::vector<pcbdc_copper>{};
    std::unique_ptr<channel::Scene> prefix_scene;
    if(prefix) {
      prefix_scene=std::make_unique<channel::Scene>(r(),*candidate.db,*channel_footprints);
      prefix_scene->set(UINT32_MAX,seed.copper);
      prefix_scene->set(UINT32_MAX-1,foreign_copper);
    }
    // One graph per immutable foreign scene, reused by all branches of this
    // tree. It cannot leak into another net or survive a proposal replacement.
    auto occupied_graph=std::make_shared<channel::Query::Graph>();
    auto prices = channel_prices(id, generation);
    // Other selections are immutable during this tree construction. Cache only
    // exact geometry conflicts, and discard the cache before any selection changes.
    using ShapeKey = std::tuple<int64_t,int64_t,int64_t,int64_t,int64_t,
                                int64_t,int32_t,uint32_t>;
    std::map<ShapeKey, std::vector<uint32_t>> foreign_shape_cache;
    std::vector<uint32_t> foreign_marks(tasks.size());
    uint32_t foreign_stamp = 0;
    auto foreign_conflicts = [&](const std::vector<pcbdc_copper> &metal) {
      if (++foreign_stamp == 0) {
        std::fill(foreign_marks.begin(), foreign_marks.end(), 0);
        ++foreign_stamp;
      }
      uint32_t count = 0;
      for (const auto &m : metal) {
        auto a=std::pair{m.x1,m.y1}, b=std::pair{m.x2,m.y2};
        if (b<a) std::swap(a,b);
        const ShapeKey key{a.first,a.second,b.first,b.second,m.width_nm,
                           m.drill_nm,m.net,m.layers};
        auto found = foreign_shape_cache.find(key);
        std::vector<uint32_t> uncached;
        if (found == foreign_shape_cache.end()) {
          const auto bounds = spatial_bounds(m);
          for (uint32_t t = 0; t < tasks.size(); ++t) {
            if (t == id || selected[t] < 0) continue;
            const auto &other = tasks[t].alternatives[size_t(selected[t])];
            if (!other.spatial.empty() && metal_indexed_conflict(m, bounds, other, 0))
              uncached.push_back(t);
          }
          if (foreign_shape_cache.size() < 100'000)
            found = foreign_shape_cache.emplace(key, std::move(uncached)).first;
        }
        const auto &hits = found == foreign_shape_cache.end() ? uncached : found->second;
        for (auto t : hits)
          if (foreign_marks[t] != foreign_stamp) {
            foreign_marks[t] = foreign_stamp;
            ++count;
          }
      }
      return count;
    };
    std::vector<pcbdc_point> centers;
    std::vector<int64_t> xs, ys;
    for (const auto &group : task.tree_nodes) {
      gg::Real x = 0, y = 0;
      for (auto pad : group) {
        auto p = candidate.pad(pad);
        x += p.x; y += p.y;
      }
      centers.push_back({std::llround(x / group.size()), std::llround(y / group.size())});
      xs.push_back(centers.back().x); ys.push_back(centers.back().y);
    }
    std::sort(xs.begin(), xs.end()); std::sort(ys.begin(), ys.end());
    std::vector<size_t> roots(centers.size());
    std::iota(roots.begin(), roots.end(), 0);
    std::stable_sort(roots.begin(), roots.end(), [&](auto a, auto b) {
      return std::abs(centers[a].x - xs[xs.size()/2]) + std::abs(centers[a].y - ys[ys.size()/2]) <
             std::abs(centers[b].x - xs[xs.size()/2]) + std::abs(centers[b].y - ys[ys.size()/2]);
    });
    auto root_node = generation == 0 ? roots.front() : generation == 1 ? roots.back()
        : roots[(generation - 2 + base.state->options.seed) % roots.size()];
    if(prefix) {
      require(prefix->paths.size()==1,"Joint tree prefix must be one connected trunk");
      bool found=false;
      for(size_t g=0;g<task.tree_nodes.size();++g)
        if(std::find(task.tree_nodes[g].begin(),task.tree_nodes[g].end(),prefix->paths[0].a)!=task.tree_nodes[g].end()) {
          root_node=g;found=true;break;
        }
      require(found,"Joint tree trunk has no rooted terminal component");
    }
    const auto root_pad = task.tree_nodes[root_node].front();
    Alternative tree=prefix?*prefix:Alternative{};
    std::vector<uint32_t> metal_parent(tree.copper.size(),0);
    tree.pattern = prefix ? "joint-channel-tree" : "connected-net-tree/" + std::to_string(generation);
    tree.root_pad = root_pad;
    tree.attached_groups.clear();
    std::vector<bool> joined(centers.size()); joined[root_node] = true;
    if(prefix) {
      tree.path_parents.assign(1,absent);
      for(size_t g=0;g<task.tree_nodes.size();++g)
        for(auto pad:task.tree_nodes[g])
          if(pad==prefix->paths[0].a || pad==prefix->paths[0].b)joined[g]=true;
    }
    for(size_t g=0;g<joined.size();++g)if(joined[g])tree.attached_groups.push_back(uint32_t(g));
    std::vector<size_t> failed_at(centers.size(), SIZE_MAX);
    auto length = [](const std::vector<RoutePoint> &path) {
      double value = 0;
      for (size_t i = 1; i < path.size(); ++i)
        value += path[i-1].layer != path[i].layer ? 2'000'000 :
            std::hypot(double(path[i].point.x-path[i-1].point.x), double(path[i].point.y-path[i-1].point.y));
      return value;
    };
    auto projection = [](pcbdc_point toward, const pcbdc_copper &m) {
      gg::Real dx = m.x2-m.x1, dy = m.y2-m.y1, den = dx*dx+dy*dy;
      auto t = den ? std::clamp(((toward.x-m.x1)*dx+(toward.y-m.y1)*dy)/den, gg::Real(0), gg::Real(1)) : 0;
      return pcbdc_point{std::llround(m.x1+t*dx), std::llround(m.y1+t*dy)};
    };
    for (size_t attempt = 0; attempt < centers.size()*centers.size(); ++attempt) {
      check();
      size_t target_node = centers.size();
      double nearest = std::numeric_limits<double>::infinity();
      for (size_t g = 0; g < centers.size(); ++g) {
        if (joined[g] || failed_at[g] == tree.paths.size()) continue;
        double distance = double(std::abs(centers[g].x-centers[root_node].x)+std::abs(centers[g].y-centers[root_node].y));
        for (auto m : tree.copper) {
          auto p = projection(centers[g], m);
          distance = std::min(distance, double(std::abs(p.x-centers[g].x)+std::abs(p.y-centers[g].y)));
        }
        if (distance < nearest) { nearest = distance; target_node = g; }
      }
      if (target_node == centers.size()) break;
      auto sources = tree_ports(root_pad, centers[target_node], &task.tree_nodes[root_node]);
      std::set<std::tuple<int64_t,int64_t,uint32_t>> anchors;
      for (size_t mi=0; mi<tree.copper.size(); ++mi) {
        auto m=tree.copper[mi];
        for (auto at : {projection(centers[target_node], m), pcbdc_point{m.x1,m.y1}, pcbdc_point{m.x2,m.y2}})
          for (auto layer : r().layers)
            if ((m.layers & allowed & (uint32_t(1)<<layer)) && anchors.insert({at.x,at.y,layer}).second)
              sources.push_back({tree.root_pad, {{at,layer}}, metal_parent[mi]});
      }
      auto targets = tree_ports(task.tree_nodes[target_node].front(), centers[root_node], &task.tree_nodes[target_node]);
      auto order = [&](auto &ports, pcbdc_point toward) {
        std::stable_sort(ports.begin(), ports.end(), [&](const auto &a, const auto &b) {
          auto score = [&](const auto &p) { auto at=p.path.back().point;
            return length(p.path)+double(std::abs(at.x-toward.x)+std::abs(at.y-toward.y)); };
          return score(a) < score(b);
        });
      };
      order(sources, centers[target_node]); order(targets, centers[root_node]);
      std::vector<RoutePoint> best_path;
      std::vector<pcbdc_copper> best_metal;
      uint32_t best_source = root_pad, best_target = task.tree_nodes[target_node].front();
      uint32_t best_parent = absent;
      std::optional<channel::Port> detour_source,detour_target;
      double best_cost = std::numeric_limits<double>::infinity();
      auto consider = [&](std::vector<RoutePoint> path, uint32_t source, uint32_t target, uint32_t parent) {
        check(); ++proposals; ++task.tested;
        path = compact_path(path);
        auto cost = length(path) + prices(path);
        if (cost >= best_cost) return;
        auto metal = copper(path, net);
        if (!geometry->legal(metal)) { ++task.static_rejections; return; }
        if (conflicts(metal, tree.copper)) { ++task.coupling_rejections; return; }
        if(prefix && conflicts(metal,foreign_copper)) {++task.coupling_rejections;return;}
        cost+=double(foreign_conflicts(metal))*100'000'000*double(generation+1);
        if(cost>=best_cost)return;
        best_cost=cost; best_path=std::move(path); best_metal=std::move(metal);
        best_source=source; best_target=target;
        best_parent=parent;
      };
      for (auto layer : r().layers) {
        if (!(allowed & (uint32_t(1)<<layer))) continue;
        size_t si=0;
        for (const auto &s : sources) {
          if (s.path.back().layer != layer) continue;
          if (si++ >= 4) break;
          size_t ti=0;
          for (const auto &t : targets) {
            if (t.path.back().layer != layer) continue;
            if (ti++ >= 4) break;
            auto a=s.path.back().point, b=t.path.back().point;
            for (uint32_t pattern=0; pattern<5; ++pattern) {
              std::vector<RoutePoint> path=s.path;
              if (pattern==0 && a.x!=b.x && a.y!=b.y) continue;
              if (pattern==1) path.push_back({{a.x,b.y},layer});
              if (pattern==2) path.push_back({{b.x,a.y},layer});
              if (pattern==3) { auto x=snap((a.x+b.x)/2);path.push_back({{x,a.y},layer});path.push_back({{x,b.y},layer}); }
              if (pattern==4) { auto y=snap((a.y+b.y)/2);path.push_back({{a.x,y},layer});path.push_back({{b.x,y},layer}); }
              path.insert(path.end(),t.path.rbegin(),t.path.rend());
              const auto before=best_cost;
              consider(std::move(path),s.witness,t.witness,s.dependency);
              if(best_cost<before){detour_source=s;detour_target=t;}
            }
          }
        }
      }
      // Derive shifted trunks from the exact copper that conflicts with the
      // best cheap pattern. These are new alternatives, not hard exclusions of
      // other proposals. Width, clearance and full-stack via rules stay exact.
      if(detour_source && detour_target && foreign_conflicts(best_metal)) {
        std::set<int64_t> shift_x,shift_y;
        const auto own=d()->nets()->Get(net);
        for(uint32_t t=0;t<tasks.size();++t)if(t!=id && selected[t]>=0)
          for(auto m:best_metal)
            for(auto other:tasks[t].alternatives[size_t(selected[t])].copper)
              if(copper_conflict(*candidate.db,m,other)) {
                auto gap=std::max(own->clearance_nm(),d()->nets()->Get(uint32_t(other.net))->clearance_nm());
                auto radius=(own->width_nm()+other.width_nm+1)/2+gap+2;
                if(m.drill_nm && other.drill_nm)
                  radius=std::max(radius,(m.drill_nm+other.drill_nm+1)/2+
                      std::max(d()->rules()->hole_clearance_nm(),d()->rules()->pad_hole_clearance_nm())+2);
                shift_x.insert(std::min(other.x1,other.x2)-radius);shift_x.insert(std::max(other.x1,other.x2)+radius);
                shift_y.insert(std::min(other.y1,other.y2)-radius);shift_y.insert(std::max(other.y1,other.y2)+radius);
              }
        const auto &s=*detour_source,&t=*detour_target;
        const auto a=s.path.back(),b=t.path.back();
        for(auto x:shift_x){auto path=s.path;path.push_back({{x,a.point.y},a.layer});path.push_back({{x,b.point.y},a.layer});
          path.insert(path.end(),t.path.rbegin(),t.path.rend());consider(std::move(path),s.witness,t.witness,s.dependency);}
        for(auto y:shift_y){auto path=s.path;path.push_back({{a.point.x,y},a.layer});path.push_back({{b.point.x,y},a.layer});
          path.insert(path.end(),t.path.rbegin(),t.path.rend());consider(std::move(path),s.witness,t.witness,s.dependency);}
      }
      bool contested = best_path.empty();
      for (uint32_t t=0; t<tasks.size() && !contested; ++t)
        if (t!=id && selected[t]>=0)
          contested=conflicts(best_metal,tasks[t].alternatives[size_t(selected[t])].copper);
      if (contested) {
        auto key=std::tuple{r().net_class[net],allowed,retain ? net : absent};
        auto &graph=channel_graphs[key];if (!graph) graph=std::make_shared<channel::Query::Graph>();
        auto started=Clock::now();
        auto occupancy=foreign_copper;
        occupancy.insert(occupancy.end(),tree.copper.begin(),tree.copper.end());
        geometry->overlay(occupancy);
        channel::Query query(candidate,r(),*channels,*geometry,
                             prefix ? *prefix_scene : occupied_search ? *admitted_channel_scene : *fixed_channel_scene,net,base.deadline,
                             base.state->options.connection_expansions,
                             occupied_search ? occupied_graph : graph);
        auto routed=query.route(sources,targets);
        geometry->overlay({});
        channel_search_s+=base.since(started);++channel_queries;channel_graph_reuses+=routed.graph_reused;
        channel_expansions+=routed.expansions;channel_labels+=routed.labels;channel_work_limits+=routed.work_limited;
        channel_filter_s+=routed.filtering_s;channel_access_s+=routed.access_s;
        channel_connectivity_s+=routed.connectivity_s;channel_astar_s+=routed.astar_s;channel_viasites_s+=routed.via_sites_s;
        std::ostringstream trial;trial<<"{\"iteration\":"<<generation<<",\"tree_target_group\":"<<target_node
            <<",\"obstacles\":"<<quoted(prefix ? "joint-trunk-reservations" : occupied_search ? "compatible-rooted-forests" : "fixed-seed")
            <<",\"outcome\":"<<quoted(routed.outcome)<<",\"expansions\":"<<routed.expansions
            <<",\"source_ports\":"<<sources.size()<<",\"target_ports\":"<<targets.size()<<'}';
        task.channel_trials.push_back(trial.str());
        if (!routed.path.empty()) { ++channel_paths;consider(std::move(routed.path),routed.source_witness,routed.target_witness,routed.source_dependency); }
      }
      if (best_path.empty()) { failed_at[target_node]=tree.paths.size();continue; }
      if (tree.paths.empty()) tree.root_pad=best_source;
      tree.copper.insert(tree.copper.end(),best_metal.begin(),best_metal.end());
      metal_parent.insert(metal_parent.end(),best_metal.size(),uint32_t(tree.paths.size()));
      tree.path_parents.push_back(best_parent);
      tree.paths.push_back({id,net,best_source,best_target,std::move(best_path)});
      tree.attached_groups.push_back(uint32_t(target_node));joined[target_node]=true;
    }
    if (tree.paths.size() > task.partial.paths.size()) task.partial=tree;
    finish(tree);
    return tree;
  }
  void tree_pattern(uint32_t id,uint32_t generation) {
    auto tree=make_tree_pattern(id,generation);
    if(!tree.paths.empty())tasks[id].alternatives.push_back(std::move(tree));
  }
  void bundle(uint32_t id) {
    auto &task = tasks[id];
    const size_t count = task.branches.size();
    uint32_t allowed = UINT32_MAX;
    int64_t spacing = 0;
    Bounds bounds{coordinate_limit, coordinate_limit, -coordinate_limit,
                  -coordinate_limit};
    for (auto b : task.branches) {
      auto n = d()->nets()->Get(b.net);
      allowed &= n->allowed_layers();
      spacing = std::max(spacing, n->width_nm() + n->clearance_nm() + 2);
      for (auto pad : {b.a, b.b}) {
        auto p = transformed(candidate.pad(pad), task.source_axis);
        bounds.x1 = std::min(bounds.x1, p.x);
        bounds.x2 = std::max(bounds.x2, p.x);
        bounds.y1 = std::min(bounds.y1, p.y);
        bounds.y2 = std::max(bounds.y2, p.y);
      }
    }
    spacing = ((spacing + r().pitch - 1) / r().pitch) * r().pitch;
    int64_t source_min = coordinate_limit, source_max = -coordinate_limit;
    double ay = 0, by = 0;
    for (auto b : task.branches) {
      auto a = transformed(candidate.pad(b.a), task.source_axis),
           p = transformed(candidate.pad(b.b), task.source_axis);
      source_min = std::min(source_min, a.y);
      source_max = std::max(source_max, a.y);
      ay += a.y;
      by += p.y;
    }
    int direction = by >= ay ? 1 : -1;
    for (auto layer : r().layers)
      if (allowed & (uint32_t(1) << layer)) {
        auto before = task.alternatives.size();
        for (int variant = 0;
             variant < 32 && task.alternatives.size() < before + 4; ++variant) {
          check();
          int side = variant % 2 ? 1 : -1, order = (variant / 2) % 2 ? 1 : -1;
          int64_t margin = (1 + variant / 4) * 1'000'000;
          int64_t trunk =
              snap(side > 0 ? bounds.x2 + margin
                            : bounds.x1 - margin - int64_t(count) * spacing);
          int64_t fan = direction > 0
                            ? source_max + (1 + variant / 8) * 1'000'000
                            : source_min - (1 + variant / 8) * 1'000'000;
          Alternative alternative;
          alternative.layer = layer;
          alternative.pattern = "shared-corner";
          alternative.corridor = trunk;
          alternative.spacing = spacing;
          std::vector<std::vector<Alternative>> options(count);
          for (size_t i = 0; i < count; ++i) {
            auto branch = task.branches[i];
            auto trunk_x =
                trunk + int64_t(order > 0 ? i : count - 1 - i) * spacing;
            auto fan_y =
                snap(fan + direction * int64_t(side > 0 ? count - i : i + 1) *
                               spacing);
            pcbdc_point attract = transformed({trunk_x, fan_y}, task.source_axis);
            auto ap = ports(branch.a, layer, attract, 4);
            auto bp = ports(
                branch.b, layer,
                transformed(
                    {trunk_x,
                     transformed(candidate.pad(branch.b), task.source_axis).y},
                    task.source_axis),
                16);
            for (const auto &a : ap)
              for (const auto &b : bp) {
                auto src = transformed(a.back().point, task.source_axis),
                     dst = transformed(b.back().point, task.source_axis);
                std::vector<RoutePoint> path = a;
                if (task.source_axis != task.destination_axis) {
                  for (auto p :
                       {pcbdc_point{src.x, fan_y}, pcbdc_point{trunk_x, fan_y},
                        pcbdc_point{trunk_x, dst.y}})
                    path.push_back({transformed(p, task.source_axis), layer});
                } else {
                  auto lane = snap((source_max + int64_t(by / count)) / 2) +
                              int64_t(i) * spacing + side * margin;
                  for (auto p : {pcbdc_point{src.x, lane}, pcbdc_point{dst.x, lane}})
                    path.push_back({transformed(p, task.source_axis), layer});
                }
                for (auto it = b.rbegin(); it != b.rend(); ++it)
                  path.push_back(*it);
                Alternative option;
                if (add_path(task, option, branch, std::move(path), id))
                  options[i].push_back(std::move(option));
              }
          }
          uint32_t visited = 0;
          std::function<bool(size_t)> solve = [&](size_t at) {
            check();
            ++task.joint_nodes;
            if (++visited > 4096) {
              ++task.joint_budget_hits;
              return false;
            }
            if (at == count)
              return true;
            for (const auto &option : options[at]) {
              if (conflicts(option.copper, alternative.copper)) {
                ++task.coupling_rejections;
                if (alternative.paths.size() >= task.partial.paths.size()) {
                  task.partial = alternative;
                  task.rejected = option.paths.front().path;
                  task.rejection_reason = "allocated-members";
                }
                continue;
              }
              auto size = alternative.copper.size();
              alternative.copper.insert(alternative.copper.end(),
                                        option.copper.begin(),
                                        option.copper.end());
              alternative.paths.push_back(option.paths.front());
              if (solve(at + 1))
                return true;
              alternative.copper.resize(size);
              alternative.paths.pop_back();
              if (visited > 4096)
                break;
            }
            return false;
          };
          bool complete = solve(0);
          if (complete) {
            finish(alternative);
            task.alternatives.push_back(std::move(alternative));
          }
        }
      }
  }
  // ---- Maps ----
  // Coarse demand (RUDY: each connection spreads its wire over its bounding box) and capacity
  // per 2 mm bin, for the report and for pricing; they never decide legality.
  void maps() {
    auto started = Clock::now();
    mx = uint32_t((int64_t(r().nx - 1) * r().pitch + bin - 1) / bin);
    my = uint32_t((int64_t(r().ny - 1) * r().pitch + bin - 1) / bin);
    const auto cells = mx * my;
    rudy.resize(size_t(cells) * r().layers.size());
    capacity_h.resize(size_t(cells) * r().layers.size() * r().classes.size());
    capacity_v = capacity_h;
    // RUDY rectangle demand uses terminal-tree branches, not filled plane nets.
    // Plane taps are local access/transition obligations, reported separately.
    for (const auto &task : tasks)
      for (auto branch : task.branches) {
        if (branch.b == absent)
          continue;
        auto a = candidate.pad(branch.a), b = candidate.pad(branch.b);
        auto net = d()->nets()->Get(branch.net);
        auto dx = std::abs(a.x - b.x), dy = std::abs(a.y - b.y);
        auto width = std::max(bin, dx), height = std::max(bin, dy);
        auto x1 = (a.x + b.x - width) / 2, y1 = (a.y + b.y - height) / 2;
        uint32_t layers = 0;
        for (auto l : r().layers)
          layers += (net->allowed_layers() & (uint32_t(1) << l)) != 0;
        if (!layers)
          continue;
        auto demand = double(net->width_nm() + net->clearance_nm()) /
                      double(width) / double(height) / layers;
        for (uint32_t y = 0; y < my; ++y) {
          auto overlap_y = std::max<int64_t>(
              0, std::min(y1 + height, r().y0 + int64_t(y + 1) * bin) -
                     std::max(y1, r().y0 + int64_t(y) * bin));
          if (!overlap_y)
            continue;
          for (uint32_t x = 0; x < mx; ++x) {
            auto overlap_x = std::max<int64_t>(
                0, std::min(x1 + width, r().x0 + int64_t(x + 1) * bin) -
                       std::max(x1, r().x0 + int64_t(x) * bin));
            if (!overlap_x)
              continue;
            for (uint32_t l = 0; l < r().layers.size(); ++l)
              if (net->allowed_layers() & (uint32_t(1) << r().layers[l])) {
                auto &v = rudy[l * cells + y * mx + x];
                v.h +=
                    demand * double(overlap_x) * double(overlap_y) * double(dx);
                v.v +=
                    demand * double(overlap_x) * double(overlap_y) * double(dy);
              }
          }
        }
      }
    // A resource is a complete legal bin-crossing interval. Parallel lane
    // centers are separated by width+clearance, rounded UP to the fine pitch.
    // H/V inventories are alternative uses of the same space, not additive.
    for (uint32_t wc = 0; wc < r().classes.size(); ++wc) {
      auto spacing = uint32_t((r().classes[wc].width +
                               r().classes[wc].clearance + 2 + r().pitch - 1) /
                              r().pitch);
      for (uint32_t l = 0; l < r().layers.size(); ++l)
        for (uint32_t y = 0; y < my; ++y) {
          check();
          for (uint32_t x = 0; x < mx; ++x) {
            auto x1 = uint32_t(int64_t(x) * bin / r().pitch),
                 x2 = std::min(r().nx - 1,
                               uint32_t(int64_t(x + 1) * bin / r().pitch));
            auto y1 = uint32_t(int64_t(y) * bin / r().pitch),
                 y2 = std::min(r().ny - 1,
                               uint32_t(int64_t(y + 1) * bin / r().pitch));
            auto index =
                ((wc * uint32_t(r().layers.size()) + l) * my + y) * mx + x;
            for (auto yy = y1 + spacing / 2; yy < y2; yy += spacing) {
              bool free = true;
              for (auto xx = x1; xx < x2; ++xx)
                if (r().owners[r().edge(wc, l, 0, yy * r().nx + xx)] !=
                    free_owner) {
                  free = false;
                  break;
                }
              capacity_h[index] += free;
            }
            for (auto xx = x1 + spacing / 2; xx < x2; xx += spacing) {
              bool free = true;
              for (auto yy = y1; yy < y2; ++yy)
                if (r().owners[r().edge(wc, l, 1, yy * r().nx + xx)] !=
                    free_owner) {
                  free = false;
                  break;
                }
              capacity_v[index] += free;
            }
          }
        }
    }
    maps_s = base.since(started);
  }
  // ---- Selection ----
  // alternatives_conflict() and conflicts() test selected alternatives against each other
  // (cached per pair). admit() finds the part of a selection that can be laid together:
  // whole alternatives first, then single paths and rooted subsets of the ones that conflict.
  bool alternatives_conflict(uint32_t a, uint32_t ai, uint32_t b, uint32_t bi) {
    const auto &x = tasks[a].alternatives[ai], &y = tasks[b].alternatives[bi];
    if (!x.bounds.meets(y.bounds))
      return false;
    PairKey key{(uint64_t(a) << 32) | ai, (uint64_t(b) << 32) | bi};
    if (key.b < key.a)
      std::swap(key.a, key.b);
    if (auto found = conflict_cache.find(key); found != conflict_cache.end()) {
      ++conflict_cache_hits;
#if defined(PCBDC_VERIFY_GEOMETRY)
      require(conflicts(x.copper, y.copper) == found->second,
              "Cached alternative conflict disagrees with exact copper");
#endif
      return found->second;
    }
    ++conflict_cache_misses;
    auto value = x.spatial.empty() || y.spatial.empty()
                     ? conflicts(x.copper, y.copper)
                     : indexed_conflicts(x, 0, y, 0);
#if defined(PCBDC_VERIFY_GEOMETRY)
    require(value == conflicts(x.copper, y.copper),
            "Indexed alternative conflict disagrees with exhaustive copper");
#endif
    if (conflict_cache.size() < 1'000'000)
      conflict_cache.emplace(key, value);
    return value;
  }
  std::vector<std::pair<uint32_t, uint32_t>>
  conflicts(const std::vector<int32_t> &selection) {
    std::vector<std::pair<uint32_t, uint32_t>> result;
    for (uint32_t i = 0; i < tasks.size(); ++i)
      if (selection[i] >= 0)
        for (uint32_t j = 0; j < i; ++j)
          if (selection[j] >= 0) {
            if (alternatives_conflict(i, uint32_t(selection[i]), j,
                                      uint32_t(selection[j])))
              result.emplace_back(i, j);
          }
    return result;
  }
  // corridor_spine, joint_corridors and conflict_patterns: members kept in a file of their own.
#include "coordinated_corridors.hpp"
  struct Admission {
    std::vector<std::vector<uint8_t>> paths;
    std::vector<uint8_t> any;
    std::vector<std::shared_ptr<const Alternative>> packets;
    uint32_t branches = 0;
  };
  std::shared_ptr<const Alternative> path_packet(const Alternative &a,size_t path) {
    if(a.path_packets.empty())a.path_packets.resize(a.paths.size());
    if(a.path_packets[path]){++packet_cache_hits;return a.path_packets[path];}
    ++packet_cache_misses;
    auto packet=std::make_shared<Alternative>();
    packet->copper=copper(a.paths[path].path,a.paths[path].net);finish(*packet);
    const auto bytes=packet_payload(*packet);
    if(packet_cache_payload_bytes+bytes<=256*1024*1024) {
      a.path_packets[path]=packet;packet_cache_payload_bytes+=bytes;
    }
    return packet;
  }
  uint64_t packet_payload(const Alternative &a) const {
    return a.copper.capacity()*sizeof(pcbdc_copper)+
           a.spatial.capacity()*sizeof(Alternative::SpatialNode)+
           a.spatial_order.capacity()*sizeof(uint32_t)+
           a.bins.capacity()*sizeof(uint32_t)+
           a.net_bins.capacity()*sizeof(std::pair<uint32_t,uint32_t>);
  }
  std::shared_ptr<const Alternative> forest_packet(const Alternative &a,const std::vector<uint8_t> &mask) {
    if(auto found=a.forest_packets.find(mask);found!=a.forest_packets.end()) {
      ++packet_cache_hits;return found->second;
    }
    ++packet_cache_misses;
    auto packet=std::make_shared<Alternative>();
    for(size_t k=0;k<mask.size();++k)if(mask[k]) {
      const auto branch=path_packet(a,k);
      packet->copper.insert(packet->copper.end(),branch->copper.begin(),branch->copper.end());
    }
    finish(*packet);
    const auto bytes=packet_payload(*packet);
    if(a.forest_packets.size()<64 && packet_cache_payload_bytes+bytes<=256*1024*1024) {
      a.forest_packets.emplace(mask,packet);packet_cache_payload_bytes+=bytes;
    }
    return packet;
  }
  Admission admit(const std::vector<int32_t> &selection) {
    ScopedSeconds timing{admission_s};
    Admission result;
    result.paths.resize(tasks.size()); result.any.resize(tasks.size());
    result.packets.resize(tasks.size());
    auto &packets=result.packets;
    std::vector<uint32_t> order(tasks.size());std::iota(order.begin(),order.end(),0);
    std::stable_sort(order.begin(),order.end(),[&](auto a,auto b){
      if (tasks[a].priority != tasks[b].priority) return tasks[a].priority > tasks[b].priority;
      return tasks[a].branches.size()>tasks[b].branches.size();
    });
    for (auto id : order) {
      if (selection[id]<0) continue;
      const auto &a=tasks[id].alternatives[size_t(selection[id])];
      auto &accepted=result.paths[id];accepted.resize(a.paths.size());
      auto compatible=[&](const Alternative &proposal) {
        for (size_t j=0;j<tasks.size();++j)
          if (result.any[j] && j!=id && !proposal.copper.empty() && !packets[j]->copper.empty() &&
              indexed_conflicts(proposal,0,*packets[j],0)) return false;
        return true;
      };
      if (!tasks[id].net_tree) {
        if (!compatible(a)) continue;
        std::fill(accepted.begin(),accepted.end(),1);
        packets[id]=forest_packet(a,accepted);
        result.any[id]=1;result.branches+=uint32_t(a.paths.size());continue;
      }
      for (size_t k=0;k<a.paths.size();++k) {
        const auto parent=a.path_parents[k];
        if (parent!=absent && !accepted[parent]) continue;
        auto branch=path_packet(a,k);
        if (!compatible(*branch)) continue;
        accepted[k]=1;result.any[id]=1;++result.branches;
      }
      if (result.any[id]) packets[id]=forest_packet(a,accepted);
    }
    return result;
  }
  std::vector<pcbdc_copper> accepted_occupancy(uint32_t excluded) {
    auto peers=selected;peers[excluded]=-1;
    auto admission=admit(peers);
    std::vector<pcbdc_copper> occupancy;
    const std::vector<pcbdc_copper> empty;
    for(uint32_t t=0;t<tasks.size();++t) {
      const auto &metal=admission.any[t]?admission.packets[t]->copper:empty;
      admitted_channel_scene->set(t,metal);
      occupancy.insert(occupancy.end(),metal.begin(),metal.end());
    }
    return occupancy;
  }
  uint32_t compatible_branches(uint32_t id,const Alternative &a,const Admission &peers) {
    ScopedSeconds timing{compatible_branches_s};
    auto compatible=[&](const Alternative &proposal) {
      if(proposal.copper.empty())return true;
      for(uint32_t t=0;t<tasks.size();++t)
        if(t!=id && peers.any[t] && !peers.packets[t]->copper.empty() &&
            indexed_conflicts(proposal,0,*peers.packets[t],0))return false;
      return true;
    };
    if(!tasks[id].net_tree)return compatible(a)?uint32_t(a.paths.size()):0;
    std::vector<uint8_t> accepted(a.paths.size());uint32_t count=0;
    for(size_t k=0;k<a.paths.size();++k) {
      auto parent=a.path_parents[k];if(parent!=absent && !accepted[parent])continue;
      auto branch=path_packet(a,k);
      if(compatible(*branch)){accepted[k]=1;++count;}
    }
    return count;
  }
  // ---- Negotiate, publish, run ----
  // negotiate(): in each iteration every task picks its cheapest alternative under the current
  // prices; space claimed by several tasks gets dearer; new alternatives are generated around
  // the conflicts found; the best admitted selection seen is kept. publish() writes it into
  // the GlobalState with the diagnostics. run() is the entry point used by the exported functions.
  void negotiate() {
    struct Timing {
      double &value;
      Clock::time_point start = Clock::now();
      ~Timing() {
        value += std::chrono::duration<double>(Clock::now() - start).count();
      }
    } timing{negotiation_s};
    history.assign(rudy.size(), 0);
    std::vector<std::vector<uint32_t>> penalties(tasks.size());
    for (size_t i = 0; i < tasks.size(); ++i)
      penalties[i].resize(tasks[i].alternatives.size());
    std::vector<uint8_t> contested(tasks.size(), 1);
    std::tuple<uint32_t,uint32_t,uint32_t> best_score{UINT32_MAX,UINT32_MAX,UINT32_MAX};
    for (uint32_t iteration = 0; iteration < base.state->options.iterations;
         ++iteration) {
      check();
      uint32_t changed = 0;
      std::vector<uint32_t> order(tasks.size());
      std::iota(order.begin(), order.end(), 0);
      std::mt19937_64 random(base.state->options.seed + iteration);
      std::shuffle(order.begin(), order.end(), random);
      if (!iteration) {
        std::iota(order.begin(), order.end(), 0);
        std::stable_sort(order.begin(),order.end(),[&](auto a,auto b){return tasks[a].priority>tasks[b].priority;});
      }
      for (auto id : order) {
        if (iteration && !contested[id])
          continue;
        check();
        if (iteration && tasks[id].net_tree)
          tree_pattern(id, iteration + 1);
        Admission peers;
        if(negotiated_channels && iteration) {
          auto other=selected;other[id]=-1;peers=admit(other);
        }
        auto choice_cost=[&](const Alternative &a,uint32_t collisions) {
          double cost=a.length+double(a.vias)*2'000'000+
                      double(collisions)*(iteration+1)*100'000'000;
          const auto absent_paths=tasks[id].branches.size()-a.paths.size();
          if(negotiated_channels && iteration)
            cost+=double(tasks[id].branches.size()-compatible_branches(id,a,peers))*1e12+
                  double(absent_paths)*1e9;
          else cost+=double(absent_paths)*1e12;
          for(auto bin_index:a.bins)cost+=double(history[bin_index])*1'000'000;
          return cost;
        };
        double best_cost = std::numeric_limits<double>::infinity();
        int32_t choice = -1;
        uint32_t best_collisions = UINT32_MAX;
        for (uint32_t ai = 0; ai < tasks[id].alternatives.size(); ++ai) {
          auto &a = tasks[id].alternatives[ai];
          uint32_t collisions = 0;
          if (iteration)
            for (uint32_t j = 0; j < tasks.size(); ++j)
              if (j != id && selected[j] >= 0) {
                if (alternatives_conflict(id, ai, j, uint32_t(selected[j])))
                  ++collisions;
              }
          double cost = choice_cost(a,collisions);
          if (cost < best_cost) {
            best_cost = cost;
            choice = int32_t(ai);
            best_collisions = collisions;
          }
        }
        if (iteration && best_collisions > 0) {
          auto improved = conflict_patterns(id, choice, iteration);
          if (improved != choice) {
            choice = improved;
            const auto &a = tasks[id].alternatives[size_t(choice)];
            best_collisions = 0;
            for (uint32_t j = 0; j < tasks.size(); ++j)
              if (j != id && selected[j] >= 0 &&
                  alternatives_conflict(id, uint32_t(choice), j,
                                        uint32_t(selected[j])))
                ++best_collisions;
            best_cost = choice_cost(a,best_collisions);
          }
          penalties[id].resize(tasks[id].alternatives.size());
        }
        if (iteration && best_collisions > 0 && !tasks[id].bundle && !tasks[id].net_tree &&
            tasks[id].branches.front().tap == absent) {
          std::vector<pcbdc_copper> extra;
          for (uint32_t j = 0; j < tasks.size(); ++j)
            if (j != id && selected[j] >= 0) {
              const auto &metal =
                  tasks[j].alternatives[size_t(selected[j])].copper;
              extra.insert(extra.end(), metal.begin(), metal.end());
            }
          if (channel_alternative(id, extra, iteration)) {
            auto ai = uint32_t(tasks[id].alternatives.size() - 1);
            auto &a = tasks[id].alternatives.back();
            uint32_t collisions = 0;
            if (negotiated_channels)
              for (uint32_t j = 0; j < tasks.size(); ++j)
                if (j != id && selected[j] >= 0 &&
                    alternatives_conflict(id, ai, j, uint32_t(selected[j])))
                  ++collisions;
            double cost = choice_cost(a,collisions);
            if (cost < best_cost) {
              best_cost = cost;
              choice = int32_t(ai);
            }
          }
          penalties[id].resize(tasks[id].alternatives.size());
        }
        changed += selected[id] != choice;
        selected[id] = choice;
        channel_scene->set(
            id, choice >= 0 ? tasks[id].alternatives[size_t(choice)].copper
                            : std::vector<pcbdc_copper>{});
      }
      joint_corridors();
      for (size_t id = 0; id < tasks.size(); ++id)
        penalties[id].resize(tasks[id].alternatives.size());
      auto pairs = conflicts(selected);
      std::fill(contested.begin(), contested.end(), 0);
      for (auto [a, b] : pairs) {
        contested[a] = contested[b] = 1;
        ++penalties[a][size_t(selected[a])];
        ++penalties[b][size_t(selected[b])];
      }
      bool incomplete_tree = false;
      for (size_t id = 0; id < tasks.size(); ++id)
        if (tasks[id].net_tree && (selected[id] < 0 ||
            tasks[id].alternatives[size_t(selected[id])].paths.size() < tasks[id].branches.size())) {
          contested[id] = 1;
          incomplete_tree = true;
        }
      // The history price belongs to a place and is shared by the tasks competing for it.
      // It is not attached to an alternative, so a new alternative through the same place
      // pays it too.
      std::vector<uint32_t> hot;
      for (auto [a, b] : pairs) {
        const auto &x = tasks[a].alternatives[size_t(selected[a])],
                   &y = tasks[b].alternatives[size_t(selected[b])];
        for (auto u : x.copper)
          for (auto v : y.copper)
            if (copper_conflict(*candidate.db, u, v)) {
              auto gap =
                  std::max(d()->nets()->Get(uint32_t(u.net))->clearance_nm(),
                           d()->nets()->Get(uint32_t(v.net))->clearance_nm());
              auto ru = u.width_nm / 2 + gap, rv = v.width_nm / 2;
              auto x1 = std::max(std::min(u.x1, u.x2) - ru,
                                 std::min(v.x1, v.x2) - rv),
                   x2 = std::min(std::max(u.x1, u.x2) + ru,
                                 std::max(v.x1, v.x2) + rv);
              auto y1 = std::max(std::min(u.y1, u.y2) - ru,
                                 std::min(v.y1, v.y2) - rv),
                   y2 = std::min(std::max(u.y1, u.y2) + ru,
                                 std::max(v.y1, v.y2) + rv);
              for (uint32_t l = 0; l < r().layers.size(); ++l)
                if (u.layers & v.layers & (uint32_t(1) << r().layers[l]))
                  hot.push_back(map_index((x1 + x2) / 2, (y1 + y2) / 2, l));
            }
      }
      std::sort(hot.begin(), hot.end());
      hot.erase(std::unique(hot.begin(), hot.end()), hot.end());
      for (auto i : hot)
        ++history[i];
      uint32_t missing = 0;
      for (size_t i = 0; i < tasks.size(); ++i)
        if (selected[i] < 0)
          missing += uint32_t(tasks[i].branches.size());
        else
          missing += uint32_t(tasks[i].branches.size() - tasks[i].alternatives[size_t(selected[i])].paths.size());
      uint32_t required=0;for(const auto &task:tasks)required+=uint32_t(task.branches.size());
      const auto admitted = admit(selected).branches;
      auto score = negotiated_channels ? std::tuple{required-admitted,missing,uint32_t(pairs.size())}
                                       : std::tuple{missing,uint32_t(pairs.size()),0u};
      bool retained = score < best_score;
      if (retained) {
        best_score = score;
        best = selected;
      }
      std::ostringstream summary;
      summary << "{\"iteration\":" << iteration
              << ",\"missing_branches\":" << missing
              << ",\"conflicting_task_pairs\":" << pairs.size()
              << ",\"selection\":[";
      for (size_t i=0; i<selected.size(); ++i) {
        if (i) summary << ',';
        summary << selected[i];
      }
      summary << "]}";
      iteration_summaries.push_back(summary.str());
      last_selection = selected;
      std::ostringstream out;
      if (diagnostic_mode != 2) {
      out << "{\"iteration\":" << iteration
          << ",\"missing_branches\":" << missing
          << ",\"admitted_branches\":" << admitted
          << ",\"conflicting_task_pairs\":" << pairs.size()
          << ",\"changed_tasks\":" << changed
          << ",\"retained\":" << (retained ? "true" : "false")
          << ",\"selection\":[";
      for (size_t i = 0; i < selected.size(); ++i) {
        if (i)
          out << ',';
        out << selected[i];
      }
      out << "],\"conflicts\":[";
      for (size_t i = 0; i < pairs.size(); ++i) {
        if (i)
          out << ',';
        out << '[' << pairs[i].first << ',' << pairs[i].second << ']';
      }
      out << "],\"history\":[";
      for (size_t i = 0; diagnostic_mode == 0 && i < penalties.size(); ++i) {
        if (i)
          out << ',';
        out << '[';
        for (size_t j = 0; j < penalties[i].size(); ++j) {
          if (j)
            out << ',';
          out << penalties[i][j];
        }
        out << ']';
      }
      out << "],\"spatial_history\":[";
      for (size_t i = 0; i < history.size(); ++i)
        if (history[i])
          out << '[' << i << ',' << history[i] << "],";
      auto record = out.str();
      if (record.back() == ',')
        record.pop_back();
      record += "]}";
      if (diagnostic_mode == 1 && !iterations.empty()) iterations.back().clear();
      iterations.push_back(record);
      } else iterations.emplace_back();
      if (pairs.empty()) {
        termination =
            missing ? "pattern-coverage-deficit" : "allocation-converged";
        if (!missing || !incomplete_tree)
          break;
        termination = "iteration-limit";
      }
    }
    selected = best;
  }
  void publish() {
    auto &s = *base.state;
    uint64_t spatial_bytes = 0;
    for (const auto &task : tasks)
      for (const auto &alternative : task.alternatives)
        spatial_bytes += alternative.spatial.capacity() * sizeof(Alternative::SpatialNode) +
                         alternative.spatial_order.capacity() * sizeof(uint32_t);
    // Conflicting alternatives stay in the report. Only a mutually legal subset is
    // admitted for the router, and a task left out counts as not planned.
    auto pairs = conflicts(selected);
    std::vector<uint8_t> bad(tasks.size());
    for (auto [a, b] : pairs)
      bad[a] = bad[b] = 1;
    auto admission=admit(selected);
    const auto &admitted=admission.any;
    uint32_t missing = 0, admitted_branches = admission.branches, total = 0;
    for (uint32_t id=0;id<tasks.size();++id) {
      total += uint32_t(tasks[id].branches.size());
      if (selected[id] < 0) {
        missing += uint32_t(tasks[id].branches.size());
        continue;
      }
      auto &alternative = tasks[id].alternatives[size_t(selected[id])];
      missing += uint32_t(tasks[id].branches.size() - alternative.paths.size());
    }
    for (uint32_t id = 0; id < tasks.size(); ++id)
      if (selected[id] >= 0) {
        auto &a = tasks[id].alternatives[size_t(selected[id])];
        for (auto c : a.copper) {
          uint32_t layer = 0;
          if (!c.drill_nm)
            layer = uint32_t(std::countr_zero(c.layers));
          s.guides.push_back({uint32_t(c.net), layer, c.x1, c.y1, c.x2, c.y2,
                              c.drill_nm != 0, bool(bad[id])});
        }
        if (admitted[id])
          for (size_t j = 0; j < a.paths.size(); ++j) {
            if (!admission.paths[id][j]) continue;
            s.allocations.push_back(a.paths[j]);
            auto branch = tasks[id].branches[j];
            if (branch.tap != absent) {
              auto &tap = s.taps[branch.tap];
              tap.planned = true;
              tap.x = a.paths[j].path.back().point.x;
              tap.y = a.paths[j].path.back().point.y;
            }
          }
      }
    s.missing = missing;
    s.conflicts = uint32_t(pairs.size());
    s.iterations = uint32_t(iterations.size());
    s.termination = termination;
    std::ostringstream summaries;
    summaries << '[';
    for (size_t i=0; i<iteration_summaries.size(); ++i) {
      if (i) summaries << ',';
      summaries << iteration_summaries[i];
    }
    summaries << ']';
    s.coordinated_summary = summaries.str();
    if (diagnostic_mode != 2) {
    std::ostringstream data;
    data << "{\"version\":1,\"port_grid_nm\":50000,\"joint_search_node_limit\":"
            "4096,\"interfaces\":[";
    for (size_t i = 0; i < interfaces.size(); ++i) {
      if (i)
        data << ',';
      data << interfaces[i];
    }
    data << "],\"checked_plane_feedback\":{\"status\":"
         << quoted(checked_plane_feedback)
         << ",\"board_sha256\":" << quoted(checked_plane_board_sha256)
         << ",\"bridge_tasks\":" << checked_plane_bridge_tasks
         << ",\"fill_verified_after_realization\":false},\"tasks\":[";
    for (uint32_t i = 0; i < tasks.size(); ++i) {
      if (i)
        data << ',';
      auto &t = tasks[i];
      data << "{\"id\":" << i << ",\"name\":" << quoted(t.name)
           << ",\"priority\":" << t.priority
           << ",\"net_tree\":" << (t.net_tree ? "true" : "false")
           << ",\"bundle\":" << (t.bundle ? "true" : "false")
           << ",\"fill_dependent\":" << (t.fill_dependent ? "true" : "false")
           << ",\"checked_source_group\":[";
      for (size_t j = 0; j < t.checked_source_group.size(); ++j) {
        if (j)
          data << ',';
        data << t.checked_source_group[j];
      }
      data << "],\"checked_target_group\":[";
      for (size_t j = 0; j < t.checked_target_group.size(); ++j) {
        if (j)
          data << ',';
        data << t.checked_target_group[j];
      }
      data << "],\"selected\":" << selected[i]
           << ",\"admitted\":" << (admitted[i] ? "true" : "false")
           << ",\"admitted_paths\":[";
      bool first_admitted=true;
      for(size_t k=0;k<admission.paths[i].size();++k)if(admission.paths[i][k]){
        if(!first_admitted)data<<',';
        first_admitted=false;data<<k;
      }
      data << ']'
           << ",\"tested\":" << t.tested
           << ",\"static_rejections\":" << t.static_rejections
           << ",\"coupling_rejections\":" << t.coupling_rejections
           << ",\"joint_nodes\":" << t.joint_nodes
           << ",\"joint_budget_hits\":" << t.joint_budget_hits
           << ",\"branches\":[";
      for (size_t j = 0; j < t.branches.size(); ++j) {
        if (j)
          data << ',';
        auto b = t.branches[j];
        data << "{\"net\":" << b.net << ",\"a\":" << b.a << ",\"b\":" << b.b
             << ",\"tap\":" << b.tap << '}';
      }
      data << "],\"terminal_components\":[";
      for (size_t g=0; g<t.tree_nodes.size(); ++g) {
        if (g) data<<',';
        data<<'[';
        for (size_t k=0; k<t.tree_nodes[g].size(); ++k) { if(k)data<<',';data<<t.tree_nodes[g][k]; }
        data<<']';
      }
      data << "],\"alternatives\":[";
      for (size_t j = 0; j < t.alternatives.size(); ++j) {
        if (j)
          data << ',';
        // Keep stable alternative IDs; unrequested alternatives carry no geometry.
        if (diagnostic_mode == 1 && int32_t(j) != selected[i] && (last_selection.empty() || int32_t(j) != last_selection[i])) {
          data << "null";
          continue;
        }
        auto &a = t.alternatives[j];
        data << "{\"layer\":" << a.layer << ",\"pattern\":" << quoted(a.pattern)
             << ",\"root_pad\":" << a.root_pad << ",\"attached_groups\":[";
        for (size_t g=0; g<a.attached_groups.size(); ++g) { if(g)data<<',';data<<a.attached_groups[g]; }
        data << ']'
             << ",\"corridor_nm\":" << a.corridor
             << ",\"spacing_nm\":" << a.spacing << ",\"length_nm\":" << a.length
             << ",\"vias\":" << a.vias << ",\"paths\":[";
        for (size_t k = 0; k < a.paths.size(); ++k) {
          if (k)
            data << ',';
          auto &p = a.paths[k];
          data << "{\"net\":" << p.net << ",\"a\":" << p.a << ",\"b\":" << p.b
               << ",\"parent_path\":" << (a.path_parents.empty()?absent:a.path_parents[k])
               << ",\"points\":[";
          for (size_t m = 0; m < p.path.size(); ++m) {
            if (m)
              data << ',';
            auto q = p.path[m];
            data << '[' << q.point.x << ',' << q.point.y << ',' << q.layer
                 << ']';
          }
          data << "]}";
        }
        data << "]}";
      }
      data << "],\"deepest_partial\":[";
      for (size_t k = 0; diagnostic_mode == 0 && k < t.partial.paths.size(); ++k) {
        if (k)
          data << ',';
        auto &p = t.partial.paths[k];
        data << "{\"net\":" << p.net << ",\"points\":[";
        for (size_t m = 0; m < p.path.size(); ++m) {
          if (m)
            data << ',';
          auto q = p.path[m];
          data << '[' << q.point.x << ',' << q.point.y << ',' << q.layer << ']';
        }
        data << "]}";
      }
      data << "],\"channel_trials\":[";
      for (size_t q = 0; diagnostic_mode == 0 && q < t.channel_trials.size(); ++q) {
        if (q)
          data << ',';
        data << t.channel_trials[q];
      }
      data << "],\"rejection_reason\":" << quoted(t.rejection_reason)
           << ",\"rejected_path\":[";
      for (size_t m = 0; diagnostic_mode == 0 && m < t.rejected.size(); ++m) {
        if (m)
          data << ',';
        auto q = t.rejected[m];
        data << '[' << q.point.x << ',' << q.point.y << ',' << q.layer << ']';
      }
      data << "]}";
    }
    data << "],\"joint_corridor_diagnostics\":[";
    for (size_t i = 0; diagnostic_mode == 0 && i < corridor_diagnostics.size(); ++i) {
      if (i)
        data << ',';
      data << corridor_diagnostics[i];
    }
    data << "],\"iterations\":[";
    bool first_iteration = true;
    for (size_t i = 0; i < iterations.size(); ++i) {
      if (iterations[i].empty()) continue;
      if (!first_iteration) data << ',';
      first_iteration = false;
      data << iterations[i];
    }
    data << "],\"iteration_summaries\":" << s.coordinated_summary;
    data << ",\"maps\":{\"bin_nm\":" << bin << ",\"x0\":" << r().x0
         << ",\"y0\":" << r().y0 << ",\"nx\":" << mx << ",\"ny\":" << my
         << ",\"layers\":[";
    for (size_t i = 0; i < r().layers.size(); ++i) {
      if (i)
        data << ',';
      data << r().layers[i];
    }
    data << "],\"width_classes\":[";
    for (size_t i = 0; i < r().classes.size(); ++i) {
      if (i)
        data << ',';
      data << '[' << r().classes[i].width << ',' << r().classes[i].clearance
           << ']';
    }
    data << "],\"rudy_h_nm2\":[";
    for (size_t i = 0; i < rudy.size(); ++i) {
      if (i)
        data << ',';
      data << rudy[i].h;
    }
    data << "],\"rudy_v_nm2\":[";
    for (size_t i = 0; i < rudy.size(); ++i) {
      if (i)
        data << ',';
      data << rudy[i].v;
    }
    data << "],\"capacity_h\":[";
    for (size_t i = 0; i < capacity_h.size(); ++i) {
      if (i)
        data << ',';
      data << capacity_h[i];
    }
    data << "],\"capacity_v\":[";
    for (size_t i = 0; i < capacity_v.size(); ++i) {
      if (i)
        data << ',';
      data << capacity_v[i];
    }
    data << "]},\"limitations\":[\"RUDY is unvalidated rectangular tree "
            "demand; no ranking or discard authority\",\"H/V capacities are "
            "conservative complete-bin intervals for one width class at a "
            "time; directions and classes share space\",\"Static owner-pad "
            "intervals excluded from free capacity; exact ports cover "
            "net-specific access\",\"Pattern coverage deficits are not "
            "infeasibility proofs; interval fallback has sampled accesses and "
            "bounded work\",\"Plane "
            "taps require independent zone fill; electrical copper-drop bounds "
            "require the independent checker\"]}";
    data.seekp(-1, std::ios_base::end);
    data << ",\"channels\":{\"key\":" << quoted(channels->key)
         << ",\"intervals\":" << channels->intervals
         << ",\"adjacent_interval_gates\":" << channels->gates
         << ",\"regions\":[";
    for (size_t i = 0; i < channels->regions.size(); ++i) {
      if (i)
        data << ',';
      auto g = channels->regions[i];
      data << '[' << g.wc << ',' << g.layer << ',' << g.lo << ',' << g.hi << ','
           << g.y1 << ',' << g.y2 << ']';
    }
    data << "],\"fine_pitch_nm\":" << r().pitch << ",\"x0\":" << r().x0
         << ",\"y0\":" << r().y0
         << ",\"accesses_per_layer_limit\":12,\"capacity_note\":\"Fine "
            "interval states are coordinate choices, not independent tracks; "
            "exact swept occupancy negotiates shared space\"}";
    data << ",\"retained_native_seed\":" << quoted(s.retained_seed)
         << ",\"seed_partition_groups\":" << seed.groups.size() << '}';
    s.coordinated_data = data.str();
    }
    s.total_s = base.since(base.start);
    std::ostringstream report;
    report
        << std::setprecision(10)
        << "{\"status\":\"allocation-proposal-only\",\"planner\":"
        << quoted(negotiated_channels ? "negotiated-net-trees-v3" : "coordinated-corridors-v3")
        << ",\"termination\":"
        << quoted(termination) << ",\"grid_nm\":" << r().pitch
        << ",\"seed\":" << s.options.seed << ",\"cache\":" << quoted(s.cache)
        << ",\"resource_key\":" << quoted(s.resource_key)
        << ",\"pose_digest\":" << quoted(s.pose_digest)
        << ",\"tasks\":" << tasks.size()
        << ",\"checked_plane_bridge_tasks\":" << checked_plane_bridge_tasks
        << ",\"required_branches\":" << total
        << ",\"missing_pattern_branches\":" << missing
        << ",\"unplanned_connections\":" << total - admitted_branches
        << ",\"conflicting_task_pairs\":" << pairs.size()
        << ",\"admitted_branches\":" << admitted_branches
        << ",\"iterations_completed\":" << iterations.size()
        << ",\"pattern_trials\":" << proposals
        << ",\"copper_pair_tests\":" << pair_tests
        << ",\"conflict_cache_hits\":" << conflict_cache_hits
        << ",\"conflict_cache_misses\":" << conflict_cache_misses
        << ",\"conflict_cache_entries\":" << conflict_cache.size()
        << ",\"resource_bytes\":" << s.resource_bytes
        << ",\"alternative_spatial_index_bytes\":" << spatial_bytes
        << ",\"packet_cache_hits\":" << packet_cache_hits
        << ",\"packet_cache_misses\":" << packet_cache_misses
        << ",\"packet_cache_payload_bytes\":" << packet_cache_payload_bytes
        << ",\"channel_work_limits\":" << channel_work_limits
        << ",\"channel_queries\":" << channel_queries
        << ",\"channel_graph_reuses\":" << channel_graph_reuses
        << ",\"channel_price_memory_bytes\":" << price_marks.capacity() * sizeof(uint32_t)
        << ",\"channel_obstacle_model\":"
        << quoted(negotiated_channels ? "priced-connected-tree-patterns; fixed-seed-and-competing-proposal-channel-search; graph-reuse-per-immutable-scene; dependency-preserving-exact-admission"
                                      : "dynamic-exact-proposal-obstacles")
        << ",\"joint_corridor_trials\":" << joint_corridor_trials
        << ",\"joint_corridor_commits\":" << joint_corridor_commits
        << ",\"adaptive_pattern_trials\":" << adaptive_pattern_trials
        << ",\"adaptive_pattern_paths\":" << adaptive_pattern_paths
        << ",\"spine_cache_hits\":" << spine_cache_hits
        << ",\"bundle_envelope_mask_payload_bytes\":" << envelope_payload_bytes
        << ",\"channel_expansions\":" << channel_expansions
        << ",\"channel_labels\":" << channel_labels
        << ",\"channel_paths\":" << channel_paths
        << ",\"channel_resource_bytes\":" << channels->bytes
        << ",\"footprint_cache_hits\":" << channel_footprints->hits
        << ",\"footprint_cache_misses\":" << channel_footprints->misses
        << ",\"footprint_projection_bytes\":"
        << channel_footprints->stored_cuts * sizeof(channel::Footprints::Cut)
        << ",\"scene_rebuilt_rows\":" << channel_scene->rebuilt_rows
        << ",\"scene_reused_rows\":" << channel_scene->reused_rows
        << ",\"scene_projection_entries\":" << channel_scene->entries
        << ",\"channel_cache\":"
        << quoted(channel_shared ? "shared" : "rebuilt")
        << ",\"heuristic_ranking_enabled\":false,\"timing_s\":{\"channels\":"
        << channel_resources_s << ",\"channel_search\":" << channel_search_s
        << ",\"channel_overlay\":" << channel_overlay_s
        << ",\"joint_corridors_nested\":" << joint_corridors_s
        << ",\"bundle_resources_nested\":" << bundle_resources_s
        << ",\"bundle_search_nested\":" << bundle_search_s
        << ",\"adaptive_patterns_nested\":" << adaptive_patterns_s
        << ",\"channel_filter\":" << channel_filter_s
        << ",\"channel_access\":" << channel_access_s
        << ",\"channel_connectivity\":" << channel_connectivity_s
        << ",\"channel_astar\":" << channel_astar_s
        << ",\"channel_via_sites_nested\":" << channel_viasites_s
        << ",\"resources\":" << s.resources_s << ",\"access\":" << s.access_s
        << ",\"topology\":" << s.topology_s << ",\"maps\":" << maps_s
        << ",\"tree_patterns_nested\":" << tree_patterns_s
        << ",\"admission_nested\":" << admission_s
        << ",\"compatible_branches_nested\":" << compatible_branches_s
        << ",\"proposals\":" << proposals_s
        << ",\"negotiation\":" << negotiation_s
        << ",\"placement_audit\":" << s.placement_audit_s
        << ",\"total\":" << s.total_s << "},\"latency_success\":"
        << (termination == "allocation-converged" && !channel_work_limits &&
                    total == admitted_branches && s.total_s < 1
                ? "true"
                : "false")
        << ",\"retained_native_seed\":" << quoted(s.retained_seed)
        << ",\"native_complete\":false,\"kicad_verified\":false}";
    s.coordinated_report = report.str();
  }
  std::shared_ptr<GlobalState> run(const char *directory) {
    auto audit = Clock::now();
    require(placement_valid(candidate),
            "Coordinated planning requires legal placement");
    base.state->placement_audit_s = base.since(audit);
    if (retain) {
      seed = planning_seed(candidate);
      base.state->retained_seed = seed.physical_digest;
    }
    base.init(directory, false);
    auto channels_started = Clock::now();
    if (candidate.channel_resources &&
        candidate.channel_resources->key == r().key) {
      channels = candidate.channel_resources;
      channel_shared = true;
    } else {
      channels = std::make_shared<ChannelResources>(r(), base.deadline);
      candidate.channel_resources = channels;
    }
    channel_resources_s = base.since(channels_started);
    channel_footprints =
        std::make_unique<channel::Footprints>(r(), *candidate.db);
    channel_scene = std::make_unique<channel::Scene>(r(), *candidate.db,
                                                     *channel_footprints);
    channel_scene->set(UINT32_MAX, seed.copper);
    if (negotiated_channels) {
      fixed_channel_scene = std::make_unique<channel::Scene>(r(), *candidate.db,
                                                            *channel_footprints);
      fixed_channel_scene->set(UINT32_MAX, seed.copper);
      admitted_channel_scene = std::make_unique<channel::Scene>(r(),*candidate.db,
                                                               *channel_footprints);
      admitted_channel_scene->set(UINT32_MAX,seed.copper);
    }
    base.access();
    base.topology();
    topology();
    geometry = plan_geometry(
        candidate,
        std::max(.001, base.state->options.seconds - base.since(base.start)),
        r().pitch, retain);
    try {
      maps();
      auto started = Clock::now();
      for (uint32_t i = 0; i < tasks.size(); ++i) {
        check();
          if (tasks[i].net_tree) {
            tree_pattern(i, 0);
            tree_pattern(i, 1);
          } else if (tasks[i].bundle)
          bundle(i);
        else {
          single(i);
          if (tasks[i].alternatives.empty() &&
              tasks[i].branches.front().tap == absent)
            channel_alternative(i, {}, 0);
        }
      }
      proposals_s = base.since(started);
      negotiate();
    } catch (const PlanGeometryStop &) {
      if (channel_scene && channel_scene->memory_limited)
        termination = "channel-occupancy-memory-budget";
      else if (termination == "iteration-limit")
        termination = "geometry-budget";
      if (!iterations.empty())
        selected = best;
      if (iterations.empty())
        for (size_t i = 0; i < tasks.size(); ++i)
          if (!tasks[i].alternatives.empty())
            selected[i] = 0;
    }
    publish();
    return base.state;
  }
};
} // namespace coordinated
} // namespace pcbdc::native
