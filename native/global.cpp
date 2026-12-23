// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Translation unit 3 of 4: global planning.
//
// Includes geometry.hpp (and with it engine.hpp), the generated global_cache header and
// profile.hpp at the top. After GlobalPlanner and its report functions, about nine tenths of the
// way down, it includes channels.hpp and coordinated.hpp: the coordinated planner is built on
// GlobalResources, GlobalState and GlobalPlanner, so those must be complete first. The exported
// functions come last because they use both planners.
//
// A global plan works on a grid. It decides roughly where each connection runs and negotiates
// between nets that want the same space. The result (GlobalState) is stored in the candidate:
// guides and plane taps for the router to follow, and optionally exact allocations for it to lay.
//
// Parts, in order:
//   1. GlobalResources: the grid, its width classes and who may use each slot; disk cache
//   2. GlobalNet, GlobalState: the plan and its statistics
//   3. GlobalWorkspace: per-thread search labels
//   4. GlobalPlanner, the grid planner:
//        modes and width classes (hard, trunk, cls, build_necks)
//        setup (init, build_kernels)
//        terminals and topology (access, topology)
//        cost model (edge_slot, cost, permitted)
//        per-branch planning for power nets (branch_planned ... classify, terminal_cost)
//        one connection (patterns, search)
//        one net and the negotiation (stamp, route, assess, negotiate)
//        results (guides, publish_allocations)
//   5. global_report and the accessors declared in engine.hpp
//   6. channels.hpp, coordinated.hpp (the coordinated planner)
//   7. Exported functions
#include "geometry.hpp"
#include "global_cache_generated.h"
#include "profile.hpp"
#include <array>
#include <cstdlib>
#include <map>
#include <set>
#include <numeric>
#include <queue>
#include <random>
#include <span>

namespace pcbdc::native {
namespace gg = geometry;
using Clock = std::chrono::steady_clock;
constexpr uint16_t free_owner = UINT16_MAX, fixed_owner = UINT16_MAX - 1;
constexpr uint32_t no_node = UINT32_MAX;
// ---- Part 1: GlobalResources ----
// The planning grid at one pitch. A slot is one grid edge (to the next cell along x or y) on one
// routing layer for one width class, or the via site of a cell. Each slot has an owner: free,
// fixed (blocked by the outline, a keep-out or foreign pad copper), or one net (only that net may
// use it, for example at its own pads). The grid depends only on placement and rules, so it is
// shared between candidates (key) and can be cached on disk (load, save).
struct GlobalStop {};
struct WidthClass {
  int64_t width, clearance;
  bool operator==(const WidthClass &) const = default;
};
struct GlobalResources {
  static_assert(std::endian::native == std::endian::little,
                "Mapped global resource cache requires a little-endian host");
  std::string key;
  int64_t pitch, x0, y0;
  uint32_t nx, ny, cells, nodes, slots;
  std::vector<uint32_t> layers, net_class, trunk_class;
  std::vector<WidthClass> classes;
  std::vector<uint16_t> owned;
  std::shared_ptr<Mapping> mapped;
  const uint16_t *owners = nullptr;
  explicit GlobalResources(const Candidate &c, int64_t grid, bool include_copper = false,
                           bool evictable_copper = false, bool trunks = false)
      : pitch(grid), evictable(evictable_copper) {
    auto d = c.db->design;
    require(d->nets()->size() < fixed_owner, "Global net-owner limit exceeded");
    int64_t x2 = -coordinate_limit, y2 = x2;
    x0 = y0 = coordinate_limit;
    for (auto p : *d->outline()->vertices()) {
      x0 = std::min(x0, p->x());
      y0 = std::min(y0, p->y());
      x2 = std::max(x2, p->x());
      y2 = std::max(y2, p->y());
    }
    nx = static_cast<uint32_t>((x2 - x0) / pitch + 1);
    ny = static_cast<uint32_t>((y2 - y0) / pitch + 1);
    require(uint64_t(nx) * ny <= 6'000'000 && nx >= 2 && ny >= 2,
            "Global XY grid memory limit exceeded");
    cells = nx * ny;
    for (uint32_t l = 0; l < d->layers()->size(); ++l)
      if (d->layers()->Get(l)->routing())
        layers.push_back(l);
    require(!layers.empty(), "No signal-routing layers");
    for (auto net : *d->nets()) {
      WidthClass wc{net->width_nm(), net->clearance_nm()};
      auto found = std::find(classes.begin(), classes.end(), wc);
      if (found == classes.end()) {
        net_class.push_back(static_cast<uint32_t>(classes.size()));
        classes.push_back(wc);
      } else
        net_class.push_back(static_cast<uint32_t>(found - classes.begin()));
    }
    // With trunks: a second width class per net at its preferred width, used outside pad
    // necks. All trunk classes are dropped together when they would exceed the memory limits.
    trunk_class = net_class;
    if (trunks) {
      const auto narrow_classes = classes.size();
      for (uint32_t n = 0; n < d->nets()->size(); ++n) {
        const auto net = d->nets()->Get(n);
        if (net->preferred_width_nm() <= net->width_nm())
          continue;
        WidthClass wc{net->preferred_width_nm(), net->clearance_nm()};
        auto found = std::find(classes.begin(), classes.end(), wc);
        trunk_class[n] = static_cast<uint32_t>(found - classes.begin());
        if (found == classes.end())
          classes.push_back(wc);
      }
      if (classes.size() > 16 ||
          uint64_t(cells) * (2 * classes.size() * layers.size() + 1) > 80'000'000) {
        classes.resize(narrow_classes);
        trunk_class = net_class;
      }
    }
    require(classes.size() <= 16 &&
                uint64_t(cells) * layers.size() <= 16'000'000,
            "Global layer/class memory limit exceeded");
    nodes = cells * static_cast<uint32_t>(layers.size());
    const auto count =
        uint64_t(cells) * (2 * classes.size() * layers.size() + 1);
    require(count <= 80'000'000, "Global resource memory limit exceeded");
    slots = static_cast<uint32_t>(count);
    Hash h;
    const auto poses = c.pose_digest();
    h.add(poses.data(), poses.size());
    h.add(PCBDC_BUILD_FINGERPRINT, std::strlen(PCBDC_BUILD_FINGERPRINT));
    h.integer(static_cast<uint64_t>(pitch));
    if (trunk_class != net_class)
      for (auto t : trunk_class)
        h.integer(t, 4);
    // With include_copper, existing copper is part of the grid: its net owns the slots it
    // occupies, and its drills block the via sites too close to them.
    if (include_copper && has_routing_geometry(c.routing)) {
      with_copper = true;
      physical_routing_hash(h, c.routing);
      h.integer(evictable ? 1 : 0, 1);
    }
    key = h.finish();
  }
  bool with_copper = false, evictable = false;
  // With evictable copper, slots under existing copper stay free in `owned` and their net is
  // recorded here instead, so a plan may cross them at a cost and name the nets to rip up.
  std::vector<uint16_t> copper_owner;
  void mark_copper(uint32_t slot, uint16_t owner) {
    if (!evictable) {
      mark(slot, owner);
      return;
    }
    auto &v = copper_owner[slot];
    if (v == free_owner)
      v = owner;
    else if (v != owner)
      v = fixed_owner;
  }
  uint32_t edge(uint32_t wc, uint32_t l, uint32_t axis, uint32_t xy) const {
    return ((wc * static_cast<uint32_t>(layers.size()) + l) * 2 + axis) *
               cells +
           xy;
  }
  uint32_t via(uint32_t xy) const { return slots - cells + xy; }
  gg::Point point(uint32_t xy) const {
    xy %= cells;
    return {gg::Real(x0 + int64_t(xy % nx) * pitch),
            gg::Real(y0 + int64_t(xy / nx) * pitch)};
  }
  bool allowed(uint32_t slot, uint32_t net) const {
    return owners[slot] == free_owner || owners[slot] == net;
  }
  void mark(uint32_t slot, uint16_t owner) {
    auto &v = owned[slot];
    if (v == free_owner)
      v = owner;
    else if (v != owner)
      v = fixed_owner;
  }
  template <class F>
  void box(gg::Real x1, gg::Real y1, gg::Real x2, gg::Real y2, F f) const {
    int a = std::max(0, int(std::floor((x1 - x0) / pitch)) - 1);
    int b = std::min(int(nx) - 1, int(std::ceil((x2 - x0) / pitch)) + 1);
    int d = std::max(0, int(std::floor((y1 - y0) / pitch)) - 1);
    int e = std::min(int(ny) - 1, int(std::ceil((y2 - y0) / pitch)) + 1);
    for (int y = d; y <= e; ++y)
      for (int x = a; x <= b; ++x)
        f(uint32_t(y) * nx + uint32_t(x));
  }
  void build(const Candidate &c, Clock::time_point deadline) {
    auto budget = [&] {
      require(Clock::now() < deadline,
              "Global resource construction exceeded its deadline; no partial "
              "cache published");
    };
    owned.assign(slots, free_owner);
    owners = owned.data();
    if (evictable)
      copper_owner.assign(slots, free_owner);
    const auto d = c.db->design;
    const auto rules = d->rules();
    const auto outer = gg::loop(d->outline());
    std::vector<std::vector<gg::Point>> holes;
    for (auto p : *d->cutouts())
      holes.push_back(gg::loop(p));
    std::vector<uint8_t> interior(cells);
    // One geometric classification per XY sample, shared by every class/layer.
    for (uint32_t xy = 0; xy < cells; ++xy) {
      if ((xy & 4095) == 0)
        budget();
      const auto p = point(xy);
      bool in = gg::polygon_inside(p, outer);
      for (const auto &hole : holes)
        if (gg::polygon_inside(p, hole))
          in = false;
      interior[xy] = static_cast<uint8_t>(in);
    }
    for (uint32_t xy = 0; xy < cells; ++xy) {
      if ((xy & 4095) == 0)
        budget();
      const bool h = xy % nx + 1 < nx && interior[xy] && interior[xy + 1];
      const bool v = xy / nx + 1 < ny && interior[xy] && interior[xy + nx];
      for (uint32_t wc = 0; wc < classes.size(); ++wc)
        for (uint32_t l = 0; l < layers.size(); ++l) {
          if (!h)
            mark(edge(wc, l, 0, xy), fixed_owner);
          if (!v)
            mark(edge(wc, l, 1, xy), fixed_owner);
        }
      if (!interior[xy])
        mark(via(xy), fixed_owner);
    }
    // Boundary capsules include edge width and the board-edge rule. Checking
    // swept edges also catches a concave boundary between two inside samples.
    auto boundary = [&](const std::vector<gg::Point> &loop) {
      for (size_t i = 0; i < loop.size(); ++i) {
        budget();
        auto a = loop[i], b = loop[(i + 1) % loop.size()];
        gg::Real halo =
            gg::Real(rules->via_diameter_nm()) / 2 + rules->edge_nm() + 2;
        for (const auto &wc : classes)
          halo = std::max(halo, gg::Real(wc.width) / 2 + rules->edge_nm() + 2);
        box(std::min(a.x, b.x) - halo - pitch,
            std::min(a.y, b.y) - halo - pitch, std::max(a.x, b.x) + halo,
            std::max(a.y, b.y) + halo, [&](uint32_t xy) {
              auto p = point(xy);
              if (gg::point_segment(p, a, b) <
                  gg::square(gg::Real(rules->via_diameter_nm()) / 2 +
                             rules->edge_nm() + 2))
                mark(via(xy), fixed_owner);
              for (uint32_t wc = 0; wc < classes.size(); ++wc)
                for (uint32_t axis = 0; axis < 2; ++axis) {
                  auto q = p;
                  if (axis)
                    q.y += pitch;
                  else
                    q.x += pitch;
                  if (gg::segment_distance(p, q, a, b) <
                      gg::square(gg::Real(classes[wc].width) / 2 +
                                 rules->edge_nm() + 2))
                    for (uint32_t l = 0; l < layers.size(); ++l)
                      mark(edge(wc, l, axis, xy), fixed_owner);
                }
            });
      }
    };
    boundary(outer);
    for (const auto &hole : holes)
      boundary(hole);
    int64_t max_clearance = rules->clearance_nm();
    for (const auto &wc : classes)
      max_clearance = std::max(max_clearance, wc.clearance);
    for (size_t page = 0; page < c.pages.size(); ++page) {
      auto prepared = c.spatial(page);
      for (const auto &p : prepared->prepared) {
        budget();
        require(p.supported,
                "Global routing requires supported zero-offset pad primitives");
        const auto owner =
            p.net < 0 ? fixed_owner : static_cast<uint16_t>(p.net);
        const auto pc = p.net < 0
                            ? rules->clearance_nm()
                            : d->nets()->Get(uint32_t(p.net))->clearance_nm();
        gg::Real halo =
            gg::Real(rules->via_diameter_nm()) / 2 + max_clearance + 2;
        for (const auto &wc : classes)
          halo = std::max(halo, gg::Real(wc.width) / 2 +
                                    std::max(wc.clearance, pc) + 2);
        halo = std::max(halo, gg::Real(rules->via_drill_nm()) / 2 +
                                  std::max(rules->hole_clearance_nm(),
                                           rules->pad_hole_clearance_nm()) +
                                  2);
        auto dx = std::abs(p.cs) * std::max(p.hx, p.drill_hx) +
                  std::abs(p.sn) * std::max(p.hy, p.drill_hy);
        auto dy = std::abs(p.sn) * std::max(p.hx, p.drill_hx) +
                  std::abs(p.cs) * std::max(p.hy, p.drill_hy);
        auto local = [&](gg::Point a, bool drill) {
          auto x = a.x - (drill ? p.drill_x : p.x),
               y = a.y - (drill ? p.drill_y : p.y);
          return gg::Point{p.cs * x - p.sn * y, p.sn * x + p.cs * y};
        };
        box(p.x - dx - halo - pitch, p.y - dy - halo - pitch, p.x + dx + halo,
            p.y + dy + halo, [&](uint32_t xy) {
              auto a = point(xy);
              const auto via_distance =
                  gg::segment_rectangle(local(a, false), local(a, false),
                                        p.hx - p.corner, p.hy - p.corner);
              if (p.layers &&
                  via_distance <
                      gg::square(gg::Real(rules->via_diameter_nm()) / 2 +
                                 std::max(max_clearance, pc) + p.corner + 2))
                mark(via(xy), owner);
              if (p.smd && !p.via_in_pad &&
                  via_distance <
                      gg::square(gg::Real(rules->via_diameter_nm()) / 2 +
                                 rules->same_net_pad_clearance_nm() + p.corner +
                                 2))
                mark(via(xy), fixed_owner);
              if (p.drill_radius > 0 &&
                  gg::segment_rectangle(local(a, true), local(a, true),
                                        p.drill_hx - p.drill_radius,
                                        p.drill_hy - p.drill_radius) <
                      gg::square(p.drill_radius +
                                 gg::Real(rules->via_drill_nm()) / 2 +
                                 std::max(rules->hole_clearance_nm(),
                                          rules->pad_hole_clearance_nm()) +
                                 2))
                mark(via(xy), fixed_owner);
              for (uint32_t wc = 0; wc < classes.size(); ++wc)
                for (uint32_t axis = 0; axis < 2; ++axis) {
                  auto b = a;
                  if (axis)
                    b.y += pitch;
                  else
                    b.x += pitch;
                  auto aa = local(a, false), bb = local(b, false);
                  const bool copper =
                      gg::segment_rectangle(aa, bb, p.hx - p.corner,
                                            p.hy - p.corner) <
                      gg::square(gg::Real(classes[wc].width) / 2 +
                                 std::max(classes[wc].clearance, pc) +
                                 p.corner + 2);
                  const bool drill =
                      p.drill_radius > 0 &&
                      gg::segment_rectangle(local(a, true), local(b, true),
                                            p.drill_hx - p.drill_radius,
                                            p.drill_hy - p.drill_radius) <
                          gg::square(p.drill_radius +
                                     gg::Real(classes[wc].width) / 2 +
                                     classes[wc].clearance + 2);
                  for (uint32_t l = 0; l < layers.size(); ++l) {
                    if (copper && (p.layers & (uint32_t(1) << layers[l])))
                      mark(edge(wc, l, axis, xy), owner);
                    if (drill)
                      mark(edge(wc, l, axis, xy),
                           p.nonplated ? fixed_owner : owner);
                  }
                }
            });
      }
    }
    if (with_copper)
      for (const auto &m : routing_copper(c)) {
        budget();
        const auto owner = static_cast<uint16_t>(m.net);
        const auto mc = d->nets()->Get(uint32_t(m.net))->clearance_nm();
        const gg::Point a{gg::Real(m.x1), gg::Real(m.y1)}, b{gg::Real(m.x2), gg::Real(m.y2)};
        const gg::Real half = gg::Real(m.width_nm) / 2;
        gg::Real halo = half + gg::Real(rules->via_diameter_nm()) / 2 + std::max(max_clearance, mc) + 2;
        for (const auto &wc : classes)
          halo = std::max(halo, half + gg::Real(wc.width) / 2 + std::max(wc.clearance, mc) + 2);
        if (m.drill_nm)
          halo = std::max(halo, gg::Real(m.drill_nm + rules->via_drill_nm()) / 2 +
                                    std::max(rules->hole_clearance_nm(), rules->pad_hole_clearance_nm()) + 2);
        box(std::min(a.x, b.x) - halo - pitch, std::min(a.y, b.y) - halo - pitch,
            std::max(a.x, b.x) + halo, std::max(a.y, b.y) + halo, [&](uint32_t xy) {
              const auto p = point(xy);
              const auto via_reach = gg::Real(rules->via_diameter_nm()) / 2 + half + std::max(max_clearance, mc) + 2;
              if (gg::point_segment(p, a, b) < gg::square(via_reach))
                mark_copper(via(xy), owner);
              if (m.drill_nm &&
                  gg::point_segment(p, a, b) <
                      gg::square(gg::Real(m.drill_nm + rules->via_drill_nm()) / 2 +
                                 std::max(rules->hole_clearance_nm(), rules->pad_hole_clearance_nm()) + 2))
                mark(via(xy), fixed_owner);
              for (uint32_t wc = 0; wc < classes.size(); ++wc)
                for (uint32_t axis = 0; axis < 2; ++axis) {
                  auto q = p;
                  if (axis)
                    q.y += pitch;
                  else
                    q.x += pitch;
                  if (gg::segment_distance(p, q, a, b) <
                      gg::square(gg::Real(classes[wc].width) / 2 + half + std::max(classes[wc].clearance, mc) + 2))
                    for (uint32_t l = 0; l < layers.size(); ++l)
                      if (m.drill_nm || (m.layers & (uint32_t(1) << layers[l])))
                        mark_copper(edge(wc, l, axis, xy), owner);
                }
            });
      }
    for (auto ex : *d->exclusions())
      if (ex->kind()->str() == "copper" || ex->kind()->str() == "rf") {
        auto pose =
            ex->anchor() < 0 ? pcbdc_pose{} : c.pose(uint32_t(ex->anchor()));
        auto polygon =
            gg::loop(ex->polygon(), ex->anchor() < 0 ? nullptr : &pose);
        gg::Real x1 = coordinate_limit, y1 = x1, x2 = -x1, y2 = -x1,
                 halo =
                     gg::Real(rules->via_diameter_nm()) / 2 + max_clearance + 2;
        for (const auto &wc : classes)
          halo = std::max(halo, gg::Real(wc.width) / 2 + wc.clearance + 2);
        for (auto p : polygon) {
          x1 = std::min(x1, p.x);
          y1 = std::min(y1, p.y);
          x2 = std::max(x2, p.x);
          y2 = std::max(y2, p.y);
        }
        box(x1 - halo - pitch, y1 - halo - pitch, x2 + halo, y2 + halo,
            [&](uint32_t xy) {
              auto a = point(xy);
              if (ex->layer_mask() &&
                  gg::polygon_distance(a, a, polygon) <
                      gg::square(gg::Real(rules->via_diameter_nm()) / 2 +
                                 max_clearance + 2))
                mark(via(xy), fixed_owner);
              for (uint32_t wc = 0; wc < classes.size(); ++wc)
                for (uint32_t axis = 0; axis < 2; ++axis) {
                  auto b = a;
                  if (axis)
                    b.y += pitch;
                  else
                    b.x += pitch;
                  if (gg::polygon_distance(a, b, polygon) <
                      gg::square(gg::Real(classes[wc].width) / 2 +
                                 classes[wc].clearance + 2))
                    for (uint32_t l = 0; l < layers.size(); ++l)
                      if (ex->layer_mask() & (uint32_t(1) << layers[l]))
                        mark(edge(wc, l, axis, xy), fixed_owner);
                }
            });
      }
  }
  bool load(const std::filesystem::path &path) {
    if (!std::filesystem::exists(path))
      return false;
    try {
      auto map = std::make_shared<Mapping>(path.c_str());
      flatbuffers::Verifier verifier(map->bytes(), map->size);
      if (!pcbdc::cache::VerifyGlobalResourcesBuffer(verifier))
        return false;
      auto cache = pcbdc::cache::GetGlobalResources(map->bytes());
      if (cache->major() != 1 || cache->key()->str() != key ||
          cache->owners()->size() != slots ||
          !hex_digest(cache->payload_sha256()))
        return false;
      Hash h;
      h.add(cache->owners()->data(), size_t(slots) * sizeof(uint16_t));
      if (h.finish() != cache->payload_sha256()->str())
        return false;
      for (auto owner : *cache->owners())
        if (owner != free_owner && owner != fixed_owner &&
            owner >= net_class.size())
          return false;
      mapped = std::move(map);
      owners = cache->owners()->data();
      return true;
    } catch (const std::exception &) {
      return false;
    }
  }
  void save(const std::filesystem::path &path) const {
    flatbuffers::FlatBufferBuilder builder;
    Hash h;
    h.add(owners, size_t(slots) * sizeof(uint16_t));
    auto digest = builder.CreateString(h.finish()),
         cache_key = builder.CreateString(key);
    auto vector = builder.CreateVector(owners, slots);
    auto root = pcbdc::cache::CreateGlobalResources(builder, 1, cache_key,
                                                    digest, vector);
    pcbdc::cache::FinishGlobalResourcesBuffer(builder, root);
    publish(path.c_str(), builder.GetBufferPointer(), builder.GetSize());
  }
};

// ---- Part 2: GlobalNet and GlobalState ----
// GlobalNet: one net during planning (terminals, their access nodes, the tree topology, the
// slots it uses). GlobalState: the finished plan as stored in the candidate.
struct GlobalNet {
  struct Connection {
    uint8_t outcome = 0;
    uint64_t expansions = 0;
    // Rail options only: the path's price without congestion (RAIL_ORDERS) and its length.
    uint64_t cost = 0, length_nm = 0;
  };
  // When planning around existing copper: terminals that copper already joins form one
  // group; the topology connects groups, and the tree starts from the whole root group.
  // Empty when planning from nothing.
  std::vector<uint32_t> group_of;
  std::vector<std::vector<uint32_t>> group_members;
  std::vector<std::vector<uint32_t>> access;
  std::vector<pcbdc_point> entry; // per terminal: where its planned branch starts (pad centre, or the end via of its escape)
  std::vector<std::pair<uint32_t, uint32_t>> topology;
  std::vector<uint32_t> used, influence;
  std::vector<Connection> outcomes;
  std::vector<uint32_t> terminal_pads, tap_indices;
  uint32_t start = 0; // the terminal the tree grows from (topology); route() seeds the tree with it
  // The planned centreline of every connection, in order. Kept so that the router can lay
  // the negotiated paths as they are, instead of searching for them again one net at a time.
  std::vector<ExactAllocation> allocations;
  bool plane = false;
  uint32_t missing = 0, conflicts = 0;
};
struct GlobalState {
  std::vector<ExactAllocation> allocations;
  std::string coordinated_report, coordinated_data, coordinated_summary;
  std::string retained_seed;
  std::string pose_digest, resource_key, termination = "iteration-limit",
                                         cache = "cold";
  std::vector<Guide> guides;
  std::vector<GlobalNet> nets;
  std::vector<PlaneTap> taps;
  std::vector<uint32_t> evicted_nets;
  uint32_t trunk_nets = 0, narrowed_nets = 0, local_necks = 0, trunk_unplanned = 0, escape_terminals = 0;
  bool hard_widths = false;
  std::vector<uint32_t> trunk_unplanned_nets;
  uint64_t expansions = 0, patterns = 0, searches = 0,
           incumbent_pruned_labels = 0;
  uint64_t pattern_connections = 0, maze_connections = 0, prefix_lines = 0,
           pattern_peak_bytes = 0;
  uint32_t required = 0, access_missing = 0, missing = 0, conflicts = 0,
           conflict_nets = 0, iterations = 0;
  double resources_s = 0, access_s = 0, topology_s = 0, routing_s = 0,
         guides_s = 0, total_s = 0;
  double patterns_s = 0, maze_s = 0, tree_s = 0, stamp_s = 0;
  double placement_audit_s = 0;
  pcbdc_global_options options{};
  uint64_t resource_bytes = 0, workspace_bytes = 0;
  // Rail options (GlobalPlanner::read_rail_options): set when any RAIL_* option was. rail_key
  // names their values and enters global_identity, so a plan made with other values is never
  // taken for this one.
  bool rail = false;
  std::string rail_key;
  uint64_t plan_cost = 0;
  uint32_t orders_tried = 0, order_kept = 0, rail_necks = 0;
  std::vector<uint64_t> order_costs;
  std::vector<uint32_t> order_missing, order_conflicts; // per order tried, beside its cost
  struct Strained {
    uint32_t net, a, b;
    uint64_t length_nm, reference_nm;
  };
  std::vector<Strained> strained;
};
struct Coupling {
  int dx, dy;
  uint32_t type;
};
// ---- Part 3: GlobalWorkspace ----
// Search labels for one thread. Labels carry a generation stamp, so starting the search of a
// new connection costs nothing. Candidates share only the immutable GlobalResources.
struct GlobalWorkspace {
  std::vector<uint32_t> distance, parent, stamp, tree_stamp, heuristic_field;
  std::vector<uint32_t> previous_goals;
  std::vector<uint8_t> goal_marker;
  std::vector<uint16_t> demand, seen;
  std::vector<uint8_t> history;
  uint32_t generation = 0;
  uint32_t tree_generation = 0;
  uint16_t seen_generation = 0;
  struct Label {
    uint32_t node, g, f;
  };
  std::vector<Label> heap;
  void resize(const GlobalResources &r) {
    distance.resize(r.nodes);
    heuristic_field.resize(r.nodes);
    goal_marker.assign(r.nodes, 0);
    previous_goals.clear();
    parent.resize(r.nodes);
    stamp.assign(r.nodes, 0);
    tree_stamp.assign(r.nodes, 0);
    generation = 0;
    demand.assign(r.slots, 0);
    history.assign(r.slots, 0);
    seen.assign(r.slots, 0);
    seen_generation = 0;
    heap.clear();
  }
  uint64_t bytes() const {
    return (distance.capacity() + parent.capacity() + stamp.capacity() +
            tree_stamp.capacity() + heuristic_field.capacity()) *
               4 +
           (demand.capacity() + seen.capacity()) * 2 + history.capacity() +
           goal_marker.capacity() + heap.capacity() * sizeof(Label);
  }
};
thread_local GlobalWorkspace global_workspace;

// ---- Part 4: GlobalPlanner ----
// Plans every net on the grid. Each net is a tree of two-terminal connections (topology); each
// connection is routed by cheap patterns first and a bounded A* search otherwise (route); nets
// that share slots pay a growing price and are re-routed until none conflict or the iterations
// run out (negotiate). The coordinated planner (coordinated.hpp) owns one GlobalPlanner as its
// `base` and reuses its resources, terminals and topology.
struct GlobalPlanner {
  // ---- Modes and width classes ----
  // Switches set by the entry points before init(), and the choice of width class per net and
  // cell: a power net planned wide (trunk) uses its narrow class inside pad necks.
  Candidate &candidate;
  std::shared_ptr<const GlobalResources> resources;
  std::shared_ptr<GlobalState> state = std::make_shared<GlobalState>();
  GlobalWorkspace &w = global_workspace;
  Clock::time_point start = Clock::now(), deadline;
  std::vector<std::vector<Coupling>> kernels;
  uint32_t present = 300;
  uint8_t search_outcome = 0;
  uint64_t prefix_lines = 0, pattern_peak_bytes = 0;
  // emit_allocations: also publish the connection paths as exact allocations. The entry point
  // then widens the search window per connection (a guides-only plan keeps 5 mm).
  bool emit_allocations = false;
  int64_t window_nm = 5'000'000;
  uint32_t plateau_limit = 3;
  // incremental: plan around existing copper. That copper owns its slots, terminals it
  // already joins form groups, and plane pads that already have a tap are skipped.
  bool incremental = false;
  // The grid includes existing copper. Only pcbdc_global_plan_realize and _evict set this; the
  // coordinated planner keeps the copper-free grid (which can be cached) and tests copper exactly.
  bool copper_resources = false, evictable_resources = false;
  // plan_widths: nets with a preferred width are planned at that width outside neck zones.
  // neck[n] marks, per cell, where net n is narrow (around its pads, and where the negotiation
  // had to narrow it); narrow_net[n] puts a whole net back to its minimum width.
  bool plan_widths = false;
  // hard_widths: a net is never put back to its minimum width and never narrowed by the
  // negotiation; a trunk that cannot be planned at its width stays unplanned and is reported
  // (trunk_unplanned), so the caller can stop early.
  bool hard_widths = false;
  std::string hard_names; // ",A,B," or empty for every trunk net
  bool hard(uint32_t n) const {
    return hard_widths && (hard_names.empty() || hard_names.find("," + candidate.db->design->nets()->Get(n)->name()->str() + ",") != std::string::npos);
  }
  int64_t neck_nm = 1'000'000;
  std::vector<std::vector<uint8_t>> neck;
  std::vector<uint8_t> narrow_net;
  bool trunk(uint32_t n) const {
    return n < neck.size() && !neck[n].empty() && !narrow_net[n];
  }
  uint32_t cls(uint32_t n, uint32_t xa, uint32_t xb) const {
    return trunk(n) && !(light_connection && n == planning_net) && !neck[n][xa] && !neck[n][xb]
               ? resources->trunk_class[n]
               : resources->net_class[n];
  }
  void mark_neck(uint32_t n, gg::Real x, gg::Real y, gg::Real reach) {
    auto &r = *resources;
    r.box(x - reach, y - reach, x + reach, y + reach, [&](uint32_t xy) {
      const auto at = r.point(xy);
      if (gg::square(at.x - x) + gg::square(at.y - y) <= reach * reach)
        neck[n][xy] = 1;
    });
  }
  void build_necks() {
    auto &r = *resources;
    const auto &db = *candidate.db;
    neck.assign(db.design->nets()->size(), {});
    narrow_net.assign(neck.size(), 0);
    for (uint32_t n = 0; n < neck.size(); ++n) {
      if (r.trunk_class[n] == r.net_class[n])
        continue;
      neck[n].assign(r.cells, 0);
      ++state->trunk_nets;
      for (auto p = db.net_offsets[n]; p < db.net_offsets[n + 1]; ++p) {
        const auto pad = db.net_pads[p];
        const auto at = candidate.pad(pad);
        const auto size = db.design->pads()->Get(pad)->size();
        // A pad about as wide as the trunk takes it directly; only narrow
        // (fine-pitch) pads need a neck to clear their neighbours.
        const bool lands = size && double(std::min(size->x(), size->y())) >= 0.8 * double(r.classes[r.trunk_class[n]].width);
        // A pad of a package with a declared fanout escapes through its via rings: the neck
        // runs to just beyond the outer ring, because a wide trunk cannot start between
        // escapes at the pin pitch.
        const auto fanout = db.design->components()->Get(uint32_t(db.design->pads()->Get(pad)->component()))->fanout();
        const double reach = fanout && !lands ? std::max(double(neck_nm), double(fanout->rings()) * double(fanout->ring_pitch_nm()) + 1'000'000.0)
                                              : lands && !hard(n) ? 200'000.0 : double(neck_nm); // hard widths: wide pads get a half-width neck in the router
        mark_neck(n, gg::Real(at.x), gg::Real(at.y),
                  gg::Real((size ? std::hypot(double(size->x()), double(size->y())) / 2 : 0) + reach));
      }
    }
  }
  // ---- Rail options (RAIL_*) ----
  // Optional pricing of trunk nets (nets with a trunk class, so only with plan_widths), all off
  // unless set; read by the entry points through read_rail_options():
  //   RAIL_COST=1: a track step costs 100 * preferred width / width of the class used, so a
  //     track's price is its resistance in squares. Where a trunk net's wide class is blocked by a
  //     static owner but its narrow class is free, it may take the narrow class at that price: a
  //     neck is a place, not a property of the whole net (rail_slot, mark_rail_necks).
  //   RAIL_ORDERS=N: negotiate N times from a clean workspace with different net orders and keep
  //     the plan with the lowest (missing, conflicts, plan cost) (negotiate).
  //   RAIL_BEND_NM=nm: each change of direction of a trunk-net path costs this length.
  //   RAIL_LIGHT_PADS=pad,pad,...: a connection whose joining terminal is a listed pad carries
  //     almost no current; it is planned in the net's narrow class at the plain step cost.
  // rail: any of them is set. Then the plan cost is computed and the report gains its rail keys.
  //   RAIL_BODY_PCT=pct: a trunk step under a component body costs pct % of normal, a step inside
  //     the net's own pad 25 % (body_zone, step_cost).
  //   RAIL_ROOT=1: a trunk net with an entry pin grows its tree from Net.branch_root.
  //   RAIL_PAD_ACCESS=1: access nodes along the edges of trunk pads at least the preferred width wide.
  bool rail = false, rail_cost = false, rail_root = false, pad_doors = false;
  uint32_t rail_orders = 1, body_pct = 0;
  int64_t rail_bend_nm = 0;
  std::vector<uint8_t> light_pad;      // per design pad: listed in RAIL_LIGHT_PADS
  bool light_connection = false;       // the connection being planned is light (planning_net)
  std::vector<uint8_t> neck_fallback;  // per net: may take its narrow class where the wide one is blocked
  std::vector<std::vector<uint32_t>> rail_cells; // per net: cells marked 2 in neck[n] by its current paths
  void read_rail_options() {
    std::string key;
    for (const char *name : {"RAIL_COST", "RAIL_ORDERS", "RAIL_BEND_NM", "RAIL_LIGHT_PADS", "RAIL_BODY_PCT",
                             "RAIL_ROOT", "RAIL_PAD_ACCESS"})
      if (const char *v = pcbdc::option(name)) {
        rail = true;
        key += std::string(name) + "=" + v + ";";
      }
    if (!rail)
      return;
    state->rail = true;
    state->rail_key = key;
    if (const char *v = pcbdc::option("RAIL_COST"))
      rail_cost = std::atoi(v) != 0;
    if (const char *v = pcbdc::option("RAIL_ORDERS"))
      rail_orders = uint32_t(std::max(1, std::atoi(v)));
    if (const char *v = pcbdc::option("RAIL_BEND_NM"))
      rail_bend_nm = std::max<int64_t>(0, std::atoll(v));
    if (const char *v = pcbdc::option("RAIL_BODY_PCT"))
      body_pct = uint32_t(std::clamp(std::atoi(v), 100, 10000));
    if (const char *v = pcbdc::option("RAIL_ROOT"))
      rail_root = std::atoi(v) != 0;
    if (const char *v = pcbdc::option("RAIL_PAD_ACCESS"))
      pad_doors = std::atoi(v) != 0;
    light_pad.assign(candidate.db->design->pads()->size(), 0);
    if (const char *v = pcbdc::option("RAIL_LIGHT_PADS"))
      for (const char *p = v; *p;) {
        char *end = nullptr;
        const auto pad = std::strtoll(p, &end, 10);
        require(end != p && pad >= 0 && uint64_t(pad) < light_pad.size(),
                "RAIL_LIGHT_PADS: expected design pad indices separated by commas");
        light_pad[size_t(pad)] = 1;
        p = *end == ',' ? end + 1 : end;
      }
  }
  // A net the rail options apply to: it has a trunk class (narrowed whole or not).
  bool rail_net(uint32_t n) const { return n < neck.size() && !neck[n].empty(); }
  uint64_t bend_cost() const { return uint64_t(rail_bend_nm) * 100 / uint64_t(resources->pitch); }
  // RAIL_BEND_NM: the bends of a path or a pattern's vertex list (consecutive straight pieces) of
  // net n, priced. A bend counts where the step leaving it uses the net's trunk class: a staircase
  // around an obstacle inside a neck is how the grid draws a narrow squeeze, not a bend of the
  // trunk, and pricing it would make every neck look dearer than crossing another net. A via
  // breaks the run, so a turn across a layer change is not counted.
  bool trunk_slot(uint32_t n, uint32_t slot) const {
    const auto &r = *resources;
    return slot < r.slots - r.cells && (slot / r.cells) / (2 * uint32_t(r.layers.size())) == r.trunk_class[n];
  }
  uint64_t bend_price(uint32_t n, std::span<const uint32_t> nodes) const {
    if (!rail_bend_nm || !trunk(n) || light_connection)
      return 0;
    const auto &r = *resources;
    uint64_t count = 0;
    int px = 0, py = 0;
    for (size_t i = 1; i < nodes.size(); ++i) {
      const auto a = nodes[i - 1], b = nodes[i];
      if (a / r.cells != b / r.cells) {
        px = py = 0;
        continue;
      }
      const int ax = int(a % r.cells % r.nx), ay = int(a % r.cells / r.nx), bx = int(b % r.cells % r.nx),
                by = int(b % r.cells / r.nx);
      const int dx = (bx > ax) - (bx < ax), dy = (by > ay) - (by < ay);
      if (!dx && !dy)
        continue;
      if ((px || py) && (dx != px || dy != py) &&
          trunk_slot(n, edge_slot(n, a, uint32_t(int64_t(a) + dx + int64_t(dy) * r.nx))))
        ++count;
      px = dx, py = dy;
    }
    return count * bend_cost();
  }
  // The slot of a track step: the class cls() gives, or with RAIL_COST the net's narrow class
  // where a static owner blocks the wide one. Only the grid's owners decide this, never demand,
  // so the choice is the same in patterns, the maze and when a path is committed.
  uint32_t rail_slot(uint32_t n, uint32_t l, uint32_t axis, uint32_t z, uint32_t other) const {
    const auto &r = *resources;
    const auto c = cls(n, z, other);
    const auto slot = r.edge(c, l, axis, z);
    if (rail_cost && c != r.net_class[n] && n < neck_fallback.size() && neck_fallback[n] && !r.allowed(slot, n)) {
      const auto narrow = r.edge(r.net_class[n], l, axis, z);
      if (r.allowed(narrow, n))
        return narrow;
    }
    return slot;
  }
  // After a path of trunk net n is chosen: the steps that took the narrow class although cls()
  // gave the wide one become neck cells of n (value 2), so that stamping, the net's later
  // connections and the published narrow flags agree with what was priced. Both cells of a
  // step are marked, as cls() and the router narrow a step when either end is a neck.
  void mark_rail_necks(uint32_t n, const std::vector<uint32_t> &path) {
    const auto &r = *resources;
    if (!rail_cost || !trunk(n) || light_connection)
      return;
    std::vector<uint32_t> marks;
    for (size_t i = 1; i < path.size(); ++i) {
      const auto a = path[i - 1], b = path[i];
      if (a / r.cells != b / r.cells)
        continue;
      const auto xa = a % r.cells, xb = b % r.cells;
      if (cls(n, xa, xb) != r.trunk_class[n])
        continue;
      const auto slot = edge_slot(n, a, b);
      if ((slot / r.cells) / (2 * uint32_t(r.layers.size())) == r.net_class[n])
        marks.push_back(xa), marks.push_back(xb);
    }
    for (auto xy : marks)
      if (!neck[n][xy]) {
        neck[n][xy] = 2;
        rail_cells[n].push_back(xy);
      }
  }
  // A net is ripped up: its rail necks go with its paths (pad necks and negotiated necks stay).
  void clear_rail_necks(uint32_t n) {
    if (n >= rail_cells.size())
      return;
    for (auto xy : rail_cells[n])
      if (neck[n][xy] == 2)
        neck[n][xy] = 0;
    rail_cells[n].clear();
  }
  // RAIL_BODY_PCT: where a trunk step runs, per trunk net and cell: 0 in the open, 1 inside one of
  // the net's own pads (the copper is there already: 25 %), 2 under a component body (body_pct %).
  // A body is the box of all pads of a component with two or more pads, shrunk by one grid step
  // so that a path that touches its outline from outside is not under it. Not under it for net n:
  // the net's own pads, and the whole box of a component on which n has two or more pads (n joins
  // those pads under that body anyway, as a regulator's pin and tab). Built once per plan, from
  // the pads' placed rectangles only; it changes costs, never the grid, so the resource key stays.
  std::vector<std::vector<uint8_t>> body_zone;
  void build_body_zones() {
    const auto &r = *resources;
    const auto d = candidate.db->design;
    body_zone.assign(neck.size(), {});
    constexpr uint32_t several = UINT32_MAX;
    std::vector<uint32_t> body(r.cells, 0); // component + 1, or several
    auto prepared_pad = [&](uint32_t pad) -> const SpatialIndex::PreparedPad & {
      const auto index = candidate.spatial(d->pads()->Get(pad)->component() / page_size);
      return index->prepared[pad - index->first_pad];
    };
    for (uint32_t c = 0; c < d->components()->size(); ++c) {
      const auto comp = d->components()->Get(c);
      if (comp->pad_count() < 2)
        continue;
      gg::Real x1 = INFINITY, y1 = INFINITY, x2 = -INFINITY, y2 = -INFINITY;
      for (uint32_t i = comp->first_pad(); i < comp->first_pad() + comp->pad_count(); ++i) {
        const auto &p = prepared_pad(i);
        const gg::Real dx = std::abs(p.cs) * p.hx + std::abs(p.sn) * p.hy, dy = std::abs(p.sn) * p.hx + std::abs(p.cs) * p.hy;
        x1 = std::min(x1, gg::Real(p.x) - dx), x2 = std::max(x2, gg::Real(p.x) + dx);
        y1 = std::min(y1, gg::Real(p.y) - dy), y2 = std::max(y2, gg::Real(p.y) + dy);
      }
      const gg::Real shrink = gg::Real(r.pitch);
      if (x2 - x1 <= 2 * shrink || y2 - y1 <= 2 * shrink)
        continue;
      r.box(x1 + shrink, y1 + shrink, x2 - shrink, y2 - shrink, [&](uint32_t xy) {
        const auto at = r.point(xy);
        if (at.x >= x1 + shrink && at.x <= x2 - shrink && at.y >= y1 + shrink && at.y <= y2 - shrink)
          body[xy] = body[xy] ? several : c + 1;
      });
    }
    for (uint32_t n = 0; n < neck.size(); ++n) {
      if (!rail_net(n))
        continue;
      auto &zone = body_zone[n];
      zone.assign(r.cells, 0);
      std::vector<uint32_t> tied; // components on which n has two or more pads
      std::map<uint32_t, uint32_t> per_component;
      for (auto i = candidate.db->net_offsets[n]; i < candidate.db->net_offsets[n + 1]; ++i)
        if (++per_component[uint32_t(d->pads()->Get(candidate.db->net_pads[i])->component())] == 2)
          tied.push_back(uint32_t(d->pads()->Get(candidate.db->net_pads[i])->component()) + 1);
      for (uint32_t xy = 0; xy < r.cells; ++xy)
        if (body[xy] && std::find(tied.begin(), tied.end(), body[xy]) == tied.end())
          zone[xy] = 2;
      for (auto i = candidate.db->net_offsets[n]; i < candidate.db->net_offsets[n + 1]; ++i) {
        const auto &p = prepared_pad(candidate.db->net_pads[i]);
        const gg::Real reach = std::max(p.hx, p.hy);
        r.box(gg::Real(p.x) - reach, gg::Real(p.y) - reach, gg::Real(p.x) + reach, gg::Real(p.y) + reach, [&](uint32_t xy) {
          const auto at = r.point(xy);
          const auto dx = at.x - gg::Real(p.x), dy = at.y - gg::Real(p.y);
          if (std::abs(p.cs * dx - p.sn * dy) <= p.hx && std::abs(p.sn * dx + p.cs * dy) <= p.hy)
            zone[xy] = 1;
        });
      }
    }
  }
  bool body_priced(uint32_t n) const {
    // Light connections pay it too: a thin track between a part's pads is no better than a wide one, and pricing
    // only the wide class made a light branch dodge round the board where a trunk would have paid for a body.
    return body_pct && n < body_zone.size() && !body_zone[n].empty() && trunk(n);
  }
  // The lowest price of one grid step for net n, for admissible bounds (heuristic, pattern bound).
  uint32_t step_floor(uint32_t n) const { return body_priced(n) ? 25 : 100; }
  // H: a later connection of the net can add neck cells on nodes of an earlier connection; the
  // earlier allocations get those flags too, so what the router lays matches the marks.
  void refresh_narrow_flags(GlobalNet &net, uint32_t n) {
    const auto &r = *resources;
    for (auto &allocation : net.allocations)
      for (size_t i = 0; i < allocation.path.size() && i < allocation.narrow.size(); ++i) {
        const auto x = allocation.path[i].point.x - r.x0, y = allocation.path[i].point.y - r.y0;
        if (x < 0 || y < 0 || x % r.pitch || y % r.pitch || x / r.pitch >= int64_t(r.nx) || y / r.pitch >= int64_t(r.ny))
          continue;
        if (neck[n][uint32_t(y / r.pitch) * r.nx + uint32_t(x / r.pitch)])
          allocation.narrow[i] = 1;
      }
  }
  // ---- Setup ----
  // init() finds or builds the GlobalResources (shared with the candidate, or loaded from the
  // cache directory) and sizes the workspace; build_kernels() precomputes which neighbouring
  // slots one used slot blocks, per pair of width classes.
  GlobalPlanner(Candidate &c, pcbdc_global_options options) : candidate(c) {
    state->options = options;
    state->pose_digest = c.pose_digest();
    deadline = start + std::chrono::duration_cast<Clock::duration>(
                           std::chrono::duration<double>(options.seconds));
  }
  double since(Clock::time_point t) const {
    return std::chrono::duration<double>(Clock::now() - t).count();
  }
  void check() {
    if (state->expansions >= state->options.expansion_budget) {
      state->termination = "expansion-budget";
      throw GlobalStop();
    }
    if (Clock::now() >= deadline) {
      state->termination = "deadline";
      throw GlobalStop();
    }
  }
  void init(const char *directory, bool maze_workspace = true) {
    auto t = Clock::now();
    auto probe =
        std::make_shared<GlobalResources>(candidate, state->options.grid_nm, copper_resources, evictable_resources, plan_widths);
    if (candidate.global_resources &&
        candidate.global_resources->key == probe->key) {
      resources = candidate.global_resources;
      state->cache = "shared";
    } else {
      resources = probe;
      std::filesystem::path file;
      if (directory && *directory) {
        std::filesystem::create_directories(directory);
        file = std::filesystem::path(directory) / (probe->key + ".pcgr");
      }
      if (!file.empty() && !probe->with_copper && probe->load(file))
        state->cache = "persisted";
      else {
        probe->build(candidate, deadline);
        if (!file.empty() && !probe->with_copper)
          probe->save(file);
      }
      candidate.global_resources = resources;
    }
    state->resource_key = resources->key;
    state->resource_bytes = uint64_t(resources->slots) * 2;
    if (maze_workspace)
      w.resize(*resources);
    state->nets.resize(candidate.db->design->nets()->size());
    if (maze_workspace)
      build_kernels();
    if (plan_widths)
      build_necks();
    rail_cells.assign(neck.size(), {});
    neck_fallback.assign(neck.size(), 0);
    for (uint32_t n = 0; rail_cost && n < neck.size(); ++n)
      neck_fallback[n] = rail_net(n) && !hard(n); // hard widths are never narrowed here either
    if (body_pct)
      build_body_zones();
    pair_fat_net.assign(candidate.db->design->nets()->size(), 0);
    for (uint32_t n = 0; n < pair_fat_net.size(); ++n)
      pair_fat_net[n] = pair_fat(candidate.db->design->nets()->Get(n)->name()->str());
    layer_scale.clear();
    if (const char *v = pcbdc::option("NET_LAYER_COST"); v && *v)
      for (uint32_t n = 0; n < candidate.db->design->nets()->size(); ++n)
        layer_scale.push_back(net_layer_scales(candidate.db->design, n));
    areas = cost_areas(candidate.db->design);
    state->resources_s = since(t);
  }
  void build_kernels() {
    auto &r = *resources;
    uint32_t types = uint32_t(r.classes.size()) * 2 + 1;
    kernels.resize(types);
    auto rules = candidate.db->design->rules();
    int64_t max_clearance = rules->clearance_nm();
    for (auto wc : r.classes)
      max_clearance = std::max(max_clearance, wc.clearance);
    auto radius = [&](uint32_t type) {
      return type + 1 == types ? gg::Real(rules->via_diameter_nm()) / 2
                               : gg::Real(r.classes[type / 2].width) / 2;
    };
    auto segment = [&](uint32_t type, gg::Point a) {
      auto b = a;
      if (type + 1 != types) {
        if (type % 2)
          b.y += r.pitch;
        else
          b.x += r.pitch;
      }
      return std::pair{a, b};
    };
    for (uint32_t src = 0; src < types; ++src)
      for (uint32_t dst = 0; dst < types; ++dst) {
        const bool via_src = src + 1 == types, via_dst = dst + 1 == types;
        auto gap = (via_src || via_dst)
                       ? max_clearance
                       : std::max(r.classes[src / 2].clearance,
                                  r.classes[dst / 2].clearance);
        auto reach = radius(src) + radius(dst) + gap + 2;
        if (via_src && via_dst)
          reach = std::max(reach,
                           gg::Real(rules->via_drill_nm() +
                                    std::max(rules->hole_clearance_nm(),
                                             rules->pad_hole_clearance_nm()) +
                                    2));
        const int halo = int(std::ceil(reach / r.pitch)) + 1;
        require(halo <= 64, "Global coupling stencil exceeds supported "
                            "width/clearance envelope");
        auto [a, b] = segment(src, {0, 0});
        for (int y = -halo; y <= halo; ++y)
          for (int x = -halo; x <= halo; ++x) {
            auto [c, d] =
                segment(dst, {gg::Real(x) * r.pitch, gg::Real(y) * r.pitch});
            if (gg::segment_distance(a, b, c, d) < reach * reach)
              kernels[src].push_back({x, y, dst});
          }
      }
  }
  // ---- Terminals and topology ----
  // access() gives every pad the grid nodes it can be reached from. topology() decides which
  // pairs of terminals to connect: a Manhattan minimum spanning tree per signal net, and for a
  // plane net one tap per pad instead of a tree.
  void access() {
    auto t = Clock::now();
    auto &r = *resources;
    const auto &db = *candidate.db;
    // A pad that already has an escape (a single chain of tracks ending in a via, as laid by
    // package access) is planned from that via, on any layer. Planned from the pad centre, the
    // connection would be laid as a second track beside the escape with a via of its own, and
    // the escape would remain as a dead end. Option PLAN_FROM_ESCAPES=0 plans from pad centres.
    const char *escapes_env = pcbdc::option("PLAN_FROM_ESCAPES");
    const bool use_escapes = !escapes_env || std::atoi(escapes_env) != 0;
    std::vector<std::vector<const pcbdc_copper *>> net_copper(state->nets.size());
    if (use_escapes)
      for (const auto &m : routing_copper(candidate))
        if (m.net >= 0 && size_t(m.net) < net_copper.size())
          net_copper[size_t(m.net)].push_back(&m);
    auto same = [](int64_t ax, int64_t ay, int64_t bx, int64_t by) {
      return std::abs(ax - bx) <= 1000 && std::abs(ay - by) <= 1000;
    };
    for (uint32_t n = 0; n < state->nets.size(); ++n) {
      auto &net = state->nets[n];
      for (auto p = db.net_offsets[n]; p < db.net_offsets[n + 1]; ++p) {
        uint32_t pad_index = db.net_pads[p];
        net.terminal_pads.push_back(pad_index);
        bool escaped = false;
        pcbdc_point escape_at{};
        if (use_escapes && !net_copper[n].empty()) {
          const auto start = candidate.pad(pad_index);
          int64_t x = start.x, y = start.y;
          const pcbdc_copper *last = nullptr;
          double length = 0;
          for (int step = 0; step < 8 && !escaped; ++step) {
            const pcbdc_copper *next = nullptr;
            int found = 0;
            for (auto m : net_copper[n]) {
              if (m == last)
                continue;
              if (m->drill_nm) {
                if (step > 0 && same(m->x1, m->y1, x, y))
                  escaped = true, escape_at = {m->x1, m->y1};
              } else if (same(m->x1, m->y1, x, y) || same(m->x2, m->y2, x, y))
                next = m, ++found;
            }
            if (escaped || found != 1)
              break;
            const bool forward = same(next->x1, next->y1, x, y);
            length += std::hypot(double(next->x2 - next->x1), double(next->y2 - next->y1));
            x = forward ? next->x2 : next->x1;
            y = forward ? next->y2 : next->y1;
            last = next;
            if (length > 5'000'000)
              break;
          }
          if (escaped)
            ++state->escape_terminals;
        }
        auto raw = db.design->pads()->Get(pad_index);
        auto prepared = candidate.spatial(raw->component() / page_size);
        const auto &pad = prepared->prepared[pad_index - prepared->first_pad];
        std::vector<std::pair<gg::Real, uint32_t>> choices;
        auto center = escaped ? escape_at : candidate.pad(pad_index);
        net.entry.push_back(center);
        const gg::Real via_reach = gg::Real(db.design->rules()->via_diameter_nm()) / 2;
        const auto half = escaped ? via_reach + 2 : std::max(pad.hx, pad.hy) + 2;
        const gg::Real box_x = escaped ? gg::Real(center.x) : pad.x, box_y = escaped ? gg::Real(center.y) : pad.y;
        auto try_cell = [&](uint32_t xy) {
              auto at = r.point(xy);
              const auto dx = at.x - pad.x, dy = at.y - pad.y;
              gg::Point local{pad.cs * dx - pad.sn * dy,
                              pad.sn * dx + pad.cs * dy};
              if (escaped) {
                if (gg::square(at.x - gg::Real(center.x)) + gg::square(at.y - gg::Real(center.y)) > gg::square(via_reach - 50'000))
                  return;
              } else if (gg::segment_rectangle(local, local, pad.hx - pad.corner,
                                        pad.hy - pad.corner) >
                  gg::square(pad.corner))
                return;
              for (uint32_t l = 0; l < r.layers.size(); ++l)
                if (((escaped ? ~uint32_t(0) : pad.layers) & db.design->nets()->Get(n)->allowed_layers()) &
                    (uint32_t(1) << r.layers[l])) {
                  const auto wc = r.net_class[n];
                  bool legal = false;
                  if (xy % r.nx + 1 < r.nx)
                    legal |= r.allowed(r.edge(wc, l, 0, xy), n);
                  if (xy % r.nx)
                    legal |= r.allowed(r.edge(wc, l, 0, xy - 1), n);
                  if (xy / r.nx + 1 < r.ny)
                    legal |= r.allowed(r.edge(wc, l, 1, xy), n);
                  if (xy / r.nx)
                    legal |= r.allowed(r.edge(wc, l, 1, xy - r.nx), n);
                  if (legal)
                    choices.push_back({gg::square(at.x - center.x) +
                                           gg::square(at.y - center.y),
                                       l * r.cells + xy});
                }
            };
        r.box(box_x - half, box_y - half, box_x + half, box_y + half, try_cell);
        std::sort(choices.begin(), choices.end());
        std::vector<uint32_t> nodes;
        // Retain alternatives on every permitted layer. Dense pads do not get
        // an unbounded advantage in the source/goal enumeration.
        for (uint32_t l = 0; l < r.layers.size(); ++l) {
          uint32_t count = 0;
          for (auto [distance, node] : choices) {
            (void)distance;
            if (node / r.cells == l && count++ < 4)
              nodes.push_back(node);
          }
        }
        if (pad_doors && !escaped && rail_net(n))
          add_doors(n, pad, nodes, choices, try_cell);
        if (nodes.empty())
          ++state->access_missing;
        net.access.push_back(std::move(nodes));
        ++state->required;
      }
    }
    state->access_s = since(t);
  }
  // RAIL_PAD_ACCESS: a trunk pad whose smaller side is at least the preferred width also gets
  // doors: one access node per preferred width along each edge, one grid step inside it, so a
  // pattern can leave straight out of the edge that faces its goal instead of from the 4 nodes
  // nearest the centre. The router lays the allocation from the pad centre to its first node
  // inside the pad copper (flagged narrow), so any door can be realized. try_cell applies the
  // ordinary legality test and appends to choices.
  template <class TryCell>
  void add_doors(uint32_t n, const SpatialIndex::PreparedPad &pad, std::vector<uint32_t> &nodes,
                 std::vector<std::pair<gg::Real, uint32_t>> &choices, TryCell &try_cell) {
    const auto &r = *resources;
    const gg::Real width = gg::Real(r.classes[r.trunk_class[n]].width), inset = gg::Real(r.pitch);
    if (2 * std::min(pad.hx, pad.hy) < width)
      return;
    auto door = [&](gg::Real lx, gg::Real ly) {
      const gg::Real x = gg::Real(pad.x) + pad.cs * lx + pad.sn * ly, y = gg::Real(pad.y) - pad.sn * lx + pad.cs * ly;
      const auto ix = std::llround((x - gg::Real(r.x0)) / gg::Real(r.pitch)), iy = std::llround((y - gg::Real(r.y0)) / gg::Real(r.pitch));
      if (ix < 0 || iy < 0 || ix >= int64_t(r.nx) || iy >= int64_t(r.ny))
        return;
      choices.clear();
      try_cell(uint32_t(iy) * r.nx + uint32_t(ix));
      for (const auto &[distance, node] : choices)
        if (std::find(nodes.begin(), nodes.end(), node) == nodes.end())
          nodes.push_back(node);
    };
    // Positions along an edge of half length `half`: the centre and every preferred width out,
    // as long as a trunk centred there stays on the pad.
    auto along = [&](gg::Real half, auto &&f) {
      for (int k = 0; gg::Real(k) * width <= half - width / 2; ++k) {
        f(gg::Real(k) * width);
        if (k)
          f(-gg::Real(k) * width);
      }
    };
    for (int side : {-1, 1}) {
      along(pad.hx, [&](gg::Real t) { door(t, side * (pad.hy - inset)); });
      along(pad.hy, [&](gg::Real t) { door(side * (pad.hx - inset), t); });
    }
  }
  void topology() {
    auto t = Clock::now();
    const auto &db = *candidate.db;
    // A deterministic Manhattan minimum spanning tree. It is not a Steiner tree: connections
    // that share grid edges are merged later, when the net is routed as one tree.
    for (uint32_t n = 0; n < state->nets.size(); ++n) {
      auto &net = state->nets[n];
      const auto count = net.access.size();
      std::vector<uint32_t> planes;
      if (db.design->planes())
        for (uint32_t p = 0; p < db.design->planes()->size(); ++p)
          // An explicit-copper net taps only its own trunk pours (Plane.trunk);
          // the explicit backbone has already joined its far terminals to them.
          if (db.design->planes()->Get(p)->net() == n &&
              (!db.design->nets()->Get(n)->require_explicit_copper() ||
               db.design->planes()->Get(p)->trunk()))
            planes.push_back(p);
      if (!planes.empty()) {
        net.plane = true;
        const auto &r = *resources;
        for (uint32_t i = 0; i < count; ++i) {
          check();
          const auto pad_id = net.terminal_pads[i];
          if (incremental && routing_plane_access(candidate, pad_id))
            continue; // already tapped by retained copper
          auto raw = db.design->pads()->Get(pad_id);
          auto center = candidate.pad(pad_id);
          PlaneTap tap{n, pad_id, planes.front(), center.x, center.y};
          std::vector<std::pair<gg::Real, uint32_t>> candidates;
          // A regional (non-reserving) pour need not cover every terminal: when
          // no plane is within 2 mm, widen the search so a distant terminal is
          // planned as a track into the nearest covered access.
          const int64_t span = int64_t(std::max(r.nx, r.ny)) * r.pitch;
          for (int64_t reach = 2'000'000;; reach *= 2) {
          for (auto plane_id : planes) {
            const auto plane = db.design->planes()->Get(plane_id);
            auto outer = gg::loop(plane->outline());
            std::vector<std::vector<gg::Point>> holes;
            for (auto h : *plane->holes())
              holes.push_back(gg::loop(h));
            auto covered = [&](gg::Point at, gg::Real radius) {
              if (!gg::polygon_inside(at, outer))
                return false;
              for (size_t e = 0; e < outer.size(); ++e)
                if (gg::point_segment(at, outer[e],
                                      outer[(e + 1) % outer.size()]) <
                    radius * radius)
                  return false;
              for (const auto &h : holes) {
                if (gg::polygon_inside(at, h))
                  return false;
                for (size_t e = 0; e < h.size(); ++e)
                  if (gg::point_segment(at, h[e], h[(e + 1) % h.size()]) <
                      radius * radius)
                    return false;
              }
              return true;
            };
            if ((raw->copper_layers() & (uint32_t(1) << plane->layer())) &&
                covered({gg::Real(center.x), gg::Real(center.y)}, 0)) {
              tap.plane = plane_id;
              tap.direct = tap.planned = true;
              break;
            }
            // Plane access is local physical work, never an ordinary ground
            // spanning tree. Alternatives participate in negotiated demand.
            const auto radius =
                gg::Real(db.design->rules()->via_diameter_nm()) / 2 +
                plane->min_thickness_nm();
            r.box(center.x - reach, center.y - reach,
                  center.x + reach, center.y + reach, [&](uint32_t xy) {
                    if (!r.allowed(r.via(xy), n) ||
                        !covered(r.point(xy), radius))
                      return;
                    auto at = r.point(xy);
                    for (uint32_t l = 0; l < r.layers.size(); ++l)
                      if ((raw->copper_layers() &
                           db.design->nets()->Get(n)->allowed_layers()) &
                          (uint32_t(1) << r.layers[l]))
                        candidates.push_back({gg::square(at.x - center.x) +
                                                  gg::square(at.y - center.y),
                                              l * r.cells + xy});
                  });
            // Keep the plane identity attached to its access alternatives.
            if (!candidates.empty()) {
              tap.plane = plane_id;
              break;
            }
          }
          if (tap.direct || !candidates.empty() || reach >= span)
            break;
          }
          const auto tap_index = uint32_t(state->taps.size());
          state->taps.push_back(tap);
          if (tap.direct)
            continue;
          std::sort(candidates.begin(), candidates.end());
          std::vector<uint32_t> sinks;
          for (const auto &[distance, node] : candidates) {
            (void)distance;
            // Spread choices so a row of adjacent pads can stagger its vias.
            const auto at = r.point(node);
            if (std::none_of(sinks.begin(), sinks.end(), [&](uint32_t other) {
                  auto q = r.point(other);
                  return node / r.cells == other / r.cells &&
                         gg::square(at.x - q.x) + gg::square(at.y - q.y) <
                             gg::square(gg::Real(300'000));
                }))
              sinks.push_back(node);
            if (sinks.size() == 24)
              break;
          }
          net.topology.push_back({uint32_t(net.access.size()), i});
          net.tap_indices.push_back(tap_index);
          net.terminal_pads.push_back(pad_id);
          net.access.push_back(std::move(sinks));
        }
        net.outcomes.resize(net.topology.size());
        continue;
      }
      if (count < 2)
        continue;
      // Groups joined by existing copper (incremental mode); otherwise one group per terminal.
      net.group_of.assign(count, 0);
      std::iota(net.group_of.begin(), net.group_of.end(), 0);
      if (const auto *components_ptr = incremental ? routing_components(candidate) : nullptr) {
        const auto &components = *components_ptr;
        std::map<uint32_t, uint32_t> ids;
        for (uint32_t i = 0; i < count; ++i) {
          const auto root = components[db.net_pads[db.net_offsets[n] + i]];
          net.group_of[i] = ids.emplace(root, uint32_t(ids.size())).first->second;
        }
      }
      const uint32_t groups = *std::max_element(net.group_of.begin(), net.group_of.end()) + 1;
      net.group_members.assign(groups, {});
      for (uint32_t i = 0; i < count; ++i)
        net.group_members[net.group_of[i]].push_back(i);
      if (groups < 2)
        continue; // already connected by retained copper
      // Prim over groups; each edge is the closest pad pair between groups.
      std::vector<int64_t> cost(groups, INT64_MAX);
      std::vector<std::pair<uint32_t, uint32_t>> best_pair(groups, {no_node, no_node});
      std::vector<bool> done(groups);
      // RAIL_LIGHT_PADS: a group of light pads only is a leaf. The tree does not start from it
      // and nothing is attached through it, unless the net has nothing else.
      std::vector<uint8_t> light_group(groups, 0);
      if (!light_pad.empty() && rail_net(n)) {
        for (uint32_t g = 0; g < groups; ++g)
          light_group[g] = std::all_of(net.group_members[g].begin(), net.group_members[g].end(),
                                       [&](uint32_t i) { return light_pad[db.net_pads[db.net_offsets[n] + i]] != 0; });
        if (std::all_of(light_group.begin(), light_group.end(), [](uint8_t v) { return v != 0; }))
          std::fill(light_group.begin(), light_group.end(), 0);
      }
      uint32_t start_group = net.group_of[branch_start(n)];   // terminal 0 unless branch-planned (then the entry)
      if (light_group[start_group])
        start_group = uint32_t(std::find(light_group.begin(), light_group.end(), 0) - light_group.begin());
      cost[start_group] = 0;
      net.start = net.group_of[branch_start(n)] == start_group ? branch_start(n) : net.group_members[start_group].front();
      for (size_t step = 0; step < groups; ++step) {
        uint32_t g = no_node;
        for (uint32_t i = 0; i < groups; ++i)
          if (!done[i] && (g == no_node || cost[i] < cost[g]))
            g = i;
        done[g] = true;
        if (best_pair[g].first != no_node)
          net.topology.push_back(best_pair[g]);
        if (light_group[g])
          continue;
        for (auto a : net.group_members[g]) {
          auto p = candidate.pad(db.net_pads[db.net_offsets[n] + a]);
          for (uint32_t h = 0; h < groups; ++h) {
            if (done[h])
              continue;
            for (auto b : net.group_members[h]) {
              auto q = candidate.pad(db.net_pads[db.net_offsets[n] + b]);
              auto dist = std::abs(p.x - q.x) + std::abs(p.y - q.y);
              if (dist < cost[h]) {
                cost[h] = dist;
                best_pair[h] = {a, b};
              }
            }
          }
        }
      }
      net.outcomes.resize(net.topology.size());
    }
    state->topology_s = since(t);
  }
  // ---- Cost model ----
  // edge_slot() maps a step between two nodes to its slot; cost() prices one step or via for
  // the net being planned (layer preferences, guarded areas, trunk vias, crossing existing
  // copper); permitted() says whether the net may use a node's layer at all.
  uint32_t edge_slot(uint32_t n, uint32_t a, uint32_t b) const {
    auto &r = *resources;
    const auto l = a / r.cells, xy = a % r.cells;
    if (l != b / r.cells)
      return r.via(xy);
    const auto z = std::min(xy, b % r.cells);
    return rail_slot(n, l, std::abs(int64_t(a) - b) == 1 ? 0 : 1, z, std::max(xy, b % r.cells));
  }
  // Preferred direction per layer (layout profile direction_bias, 0 = off): routing layers
  // alternate horizontal and vertical by index, and a step against its layer's direction
  // pays direction_bias percent of the base step cost on top.
  uint32_t direction_bias = 0;
  double via_cost_scale = 1;
  // Layout profile w_quiet_top: long nets pay quiet_top per step on the top layer, so the
  // visible layer keeps short pin-to-passive stubs and long runs go inside.
  uint32_t quiet_top = 0;
  std::vector<uint8_t> long_net;
  // With evictable copper: crossing another net's existing copper costs this much per slot
  // (about 30 free steps), so free space is always preferred.
  uint32_t eviction_cost = 3000;
  uint32_t planning_net = no_node;
  std::vector<uint8_t> pair_fat_net;
  std::vector<LayerScale> layer_scale;   // option NET_LAYER_COST: per net, cost factor of a track step on each design layer
  std::vector<CostArea> areas;   // option AREA_COST: guarded rectangles, dearer for every net but their own
  uint32_t trunk_via_factor = [] { const char *v = pcbdc::option("TRUNK_VIA_FACTOR"); return v ? uint32_t(std::clamp(std::atoi(v), 1, 32)) : 2u; }();
  // step_cost() is the price of a step without congestion (the plan cost of RAIL_ORDERS sums
  // it); cost() adds the present and history terms of the negotiation.
  uint32_t cost(uint32_t slot, bool via) const {
    return step_cost(slot, via) + present * std::min<uint32_t>(w.demand[slot], 64) +
           uint32_t(w.history[slot]) * 200;
  }
  uint32_t step_cost(uint32_t slot, bool via) const {
    auto base = via ? uint32_t(std::llround(double(std::max<int64_t>(
                          100, 2'000'000 * 100 / resources->pitch)) * via_cost_scale))
                    : 100u;
    // A power trunk prefers to stay on its layer: every via is a single barrel in series with
    // the whole current (a 0.25 mm-drill via is about 7 mOhm, as much as 15 mm of 1 mm track).
    // A trunk via therefore costs twice an ordinary one; option TRUNK_VIA_FACTOR replaces the
    // factor for the nets named in HARD_WIDTH_NETS. Large factors save vias but leave more
    // connections unplanned.
    // A fat pair trace stays on one layer: only an unbroken run can be split into the two tracks.
    if (via && planning_net != no_node && planning_net < pair_fat_net.size() && pair_fat_net[planning_net])
      base *= 20;
    if (!via && planning_net < layer_scale.size()) {
      const auto block = slot / resources->cells;
      const auto layer = (block / 2) % uint32_t(resources->layers.size());
      base = uint32_t(std::llround(double(base) * layer_scale[planning_net][resources->layers[layer]]));
    }
    if (!via && !areas.empty() && planning_net != no_node) {
      const auto block = slot / resources->cells, xy = slot % resources->cells;
      const auto layer = (block / 2) % uint32_t(resources->layers.size());
      base = uint32_t(std::llround(double(base) * area_scale(areas, planning_net, resources->layers[layer],
                                                             resources->x0 + int64_t(xy % resources->nx) * resources->pitch,
                                                             resources->y0 + int64_t(xy / resources->nx) * resources->pitch)));
    }
    // RAIL_COST: a trunk-net track step is priced by its resistance, preferred width over the
    // width of the class it uses (100 at trunk width, 250 for 0.4 mm of a 1.0 mm net). A light
    // connection carries almost no current and keeps the plain price.
    if (rail_cost && !via && rail_net(planning_net) && !light_connection) {
      const auto &r = *resources;
      const auto width = r.classes[(slot / r.cells) / (2 * uint32_t(r.layers.size()))].width;
      base = uint32_t(std::llround(double(base) * double(r.classes[r.trunk_class[planning_net]].width) / double(width)));
    }
    // RAIL_BODY_PCT: a step with both ends inside the net's own pad costs 25 %; one with an end
    // under a body the net does not join there costs body_pct %.
    if (!via && body_priced(planning_net)) {
      const auto &r = *resources;
      const auto xy = slot % r.cells, other = xy + ((slot / r.cells) % 2 ? r.nx : 1);
      const auto &zone = body_zone[planning_net];
      const auto za = zone[xy], zb = other < r.cells ? zone[other] : za;
      if (za == 1 && zb == 1)
        base = std::max<uint32_t>(1, base / 4);
      else if (za == 2 || zb == 2)
        base = uint32_t(uint64_t(base) * body_pct / 100);
    }
    if (via && planning_net != no_node && trunk(planning_net))
      base *= !hard_names.empty() && hard_names.find("," + candidate.db->design->nets()->Get(planning_net)->name()->str() + ",") != std::string::npos ? trunk_via_factor : 2;
    if (resources->evictable && planning_net != no_node) {
      const auto owner = resources->copper_owner[slot];
      if (owner != free_owner && owner != planning_net)
        base += owner == fixed_owner ? 4 * eviction_cost : eviction_cost;
    }
    if (direction_bias && !via) {
      const auto block = slot / resources->cells;
      const auto axis = block % 2, layer = (block / 2) % uint32_t(resources->layers.size());
      if (axis != (layer % 2))
        base += direction_bias;
    }
    if (quiet_top && !via && planning_net < long_net.size() && long_net[planning_net]) {
      const auto block = slot / resources->cells;
      const auto layer = (block / 2) % uint32_t(resources->layers.size());
      if (resources->layers[layer] == 0)
        base += quiet_top;
    }
    return base;
  }
  bool permitted(uint32_t n, uint32_t node) const {
    return candidate.db->design->nets()->Get(n)->allowed_layers() & (n == planning_net ? connection_mask : ~uint32_t(0)) &
           (uint32_t(1) << resources->layers[node / resources->cells]);
  }
  // ---- Per-branch planning ----
  // For a power net whose board data gives a current per pin (Net.branches) and names
  // branch-only layers (Net.branch_only_layers): a layer on which only a single load's own
  // branch may run, never copper shared by several loads. Such a net is planned as a tree
  // rooted at its strongest source, and each connection is classified by what it carries.
  // Every other net (branch_planned false) keeps all layers and starts its tree at terminal 0.
  uint32_t connection_mask = ~uint32_t(0);   // design-layer mask of the connection being planned
  bool branch_planned(uint32_t n) const {
    const auto net = candidate.db->design->nets()->Get(n);
    return net->branch_only_layers() && net->branches() && net->branches()->size() &&
           !(n < state->nets.size() && state->nets[n].plane);
  }
  const ir::BranchPin *branch_pin(uint32_t n, uint32_t pad) const {
    for (auto b : *candidate.db->design->nets()->Get(n)->branches())
      if (b->pad() == pad)
        return b;
    return nullptr;
  }
  static double peak_of(const ir::BranchPin *b) {
    double peak = 0;
    if (b && b->amps())
      for (auto a : *b->amps())
        peak = std::max(peak, a);
    return peak;
  }
  // The terminal the tree starts from: the net's strongest entry (Net.branch_root) for branch-planned nets,
  // so loads hang off the source's trunk instead of the trunk growing from whichever pad comes first.
  uint32_t branch_start(uint32_t n) const {
    if (!branch_planned(n) && !root_planned(n))
      return 0;
    const auto &db = *candidate.db;
    const auto root = db.design->nets()->Get(n)->branch_root();
    for (uint32_t i = 0; db.net_offsets[n] + i < db.net_offsets[n + 1]; ++i)
      if (int32_t(db.net_pads[db.net_offsets[n] + i]) == root)
        return i;
    return 0;
  }
  // RAIL_ROOT: a trunk net whose branches name an entry pin grows from branch_root as well.
  bool root_planned(uint32_t n) const {
    if (!rail_root || !rail_net(n))
      return false;
    const auto net = candidate.db->design->nets()->Get(n);
    if (!net->branches() || net->branch_root() < 0)
      return false;
    for (auto b : *net->branches())
      if (b->entry())
        return true;
    return false;
  }
  // Per planned connection (topology edge a -> b, b joining the tree): leaf = the only current beyond the edge is
  // b's own (b a budgeted load, not an entry or the root, every other terminal beyond it 0 A) and b's own width
  // fits within the preferred width on every branch-only layer: only then may it use a branch-only layer. live =
  // the edge carries current (a sum or b's own). Topology is in Prim order (parents before children), so one
  // reverse pass accumulates the per-mode sums of the subtree beyond each edge.
  void classify(uint32_t n, std::vector<uint8_t> &leaf, std::vector<uint8_t> &live) const {
    const auto &net = state->nets[n];
    const auto &db = *candidate.db;
    const auto d = db.design->nets()->Get(n);
    const auto only = d->branch_only_layers();
    const auto preferred = std::max(d->preferred_width_nm(), d->width_nm());
    const uint32_t count = db.net_offsets[n + 1] - db.net_offsets[n];
    size_t modes = 0;
    for (auto b : *d->branches())
      modes = std::max<size_t>(modes, b->amps() ? b->amps()->size() : 0);
    std::vector<std::vector<double>> sum(count, std::vector<double>(modes, 0.0));
    std::vector<const ir::BranchPin *> pin(count, nullptr);
    for (uint32_t i = 0; i < count; ++i)
      if ((pin[i] = branch_pin(n, db.net_pads[db.net_offsets[n] + i])) && pin[i]->amps())
        for (uint32_t m = 0; m < pin[i]->amps()->size() && m < modes; ++m)
          sum[i][m] = pin[i]->amps()->Get(m);
    for (size_t k = net.topology.size(); k-- > 0;) {
      const auto [a, b] = net.topology[k];
      if (a < count && b < count)
        for (size_t m = 0; m < modes; ++m)
          sum[a][m] += sum[b][m];
    }
    leaf.assign(net.topology.size(), 0);
    live.assign(net.topology.size(), 0);
    for (size_t k = 0; k < net.topology.size(); ++k) {
      const auto b = net.topology[k].second;
      if (b >= count)
        continue;
      double beyond = 0;
      for (auto v : sum[b])
        beyond = std::max(beyond, v);
      live[k] = beyond > 1e-9;
      // Allowed on the branch-only layer when what the edge carries fits there: the IPC-2221 width of the sum
      // beyond it (branch_amp_nm * I^(1/0.725)) and the far pad's own width (explicit override) within the preferred
      // width. A small sub-tree of a few tenths of an ampere qualifies; the trunk that carries every load
      // does not, and neither do the entry and the root.
      const auto per_amp = d->branch_amp_nm();
      bool fits = !(pin[b] && pin[b]->entry()) && int32_t(db.net_pads[db.net_offsets[n] + b]) != d->branch_root();
      for (uint32_t l = 0; fits && l < 32; ++l)
        if ((only >> l) & 1) {
          if (per_amp && l < per_amp->size() && beyond > 0)
            fits = per_amp->Get(l) * std::pow(beyond, 1.0 / 0.725) <= double(preferred);
          if (fits && pin[b] && pin[b]->min_nm() && l < pin[b]->min_nm()->size())
            fits = pin[b]->min_nm()->Get(l) <= preferred;
        }
      leaf[k] = fits;
    }
  }
  // ---- One connection ----
  // patterns() tries straight, L and Z shapes (and via variants) between two sets of nodes,
  // pricing each whole segment with prefix sums; search() is the A* fallback inside a window,
  // bounded by the cost of the best pattern found.
  uint32_t terminal_cost(uint32_t n, uint32_t node) const {
    return state->nets[n].plane
               ? cost(resources->via(node % resources->cells), true)
               : 0;
  }
  struct PatternTable {
    struct Line {
      std::vector<uint64_t> cost;
      std::vector<uint32_t> blocked;
    };
    GlobalPlanner &p;
    const GlobalResources &r;
    uint32_t net;
    std::vector<std::unique_ptr<Line>> horizontal, vertical;
    uint64_t bytes = 0;
    PatternTable(GlobalPlanner &planner, uint32_t n)
        : p(planner), r(*p.resources), net(n),
          horizontal(r.layers.size() * r.ny), vertical(r.layers.size() * r.nx) {
    }
    // The lines price steps by class; they are stale once the net's necks or the light mode
    // of the connection change (rail options only).
    void clear() {
      for (auto &line : horizontal)
        line.reset();
      for (auto &line : vertical)
        line.reset();
      bytes = 0;
    }
    uint64_t segment(uint32_t a, uint32_t b) {
      if (a == b)
        return 0;
      const auto al = a / r.cells, bl = b / r.cells, axy = a % r.cells,
                 bxy = b % r.cells;
      if (al != bl) {
        if (axy != bxy || !r.allowed(r.via(axy), net))
          return UINT64_MAX;
        return p.cost(r.via(axy), true);
      }
      const auto ax = axy % r.nx, ay = axy / r.nx, bx = bxy % r.nx,
                 by = bxy / r.nx;
      if (ax != bx && ay != by)
        return UINT64_MAX;
      const bool v = ax == bx;
      auto &cache = v ? vertical : horizontal;
      const auto key = v ? al * r.nx + ax : al * r.ny + ay;
      auto &line = cache[key];
      if (!line) {
        line = std::make_unique<Line>();
        const auto length = v ? r.ny : r.nx;
        line->cost.resize(length + 1);
        line->blocked.resize(length + 1);
        for (uint32_t i = 0; i < length; ++i) {
          auto xy = v ? i * r.nx + ax : ay * r.nx + i;
          const auto next = i + 1 < length ? (v ? xy + r.nx : xy + 1) : xy;
          auto slot = p.rail_slot(net, al, v ? 1 : 0, xy, next);
          line->cost[i + 1] = line->cost[i] + p.cost(slot, false);
          line->blocked[i + 1] = line->blocked[i] + !r.allowed(slot, net);
        }
        ++p.prefix_lines;
        bytes += uint64_t(length + 1) * 12;
        p.pattern_peak_bytes = std::max(p.pattern_peak_bytes, bytes);
      }
      const auto lo = v ? std::min(ay, by) : std::min(ax, bx),
                 hi = v ? std::max(ay, by) : std::max(ax, bx);
      return line->blocked[hi] != line->blocked[lo]
                 ? UINT64_MAX
                 : line->cost[hi] - line->cost[lo];
    }
  };
  struct PatternPath {
    uint64_t cost = UINT64_MAX;
    std::vector<uint32_t> bends;
  };
  PatternPath patterns(uint32_t n, const std::vector<uint32_t> &sources,
                       const std::vector<uint32_t> &goals,
                       PatternTable &table) {
    const auto &r = *resources;
    PatternPath best;
    const bool priced_bends = rail_bend_nm && trunk(n) && !light_connection;
    auto lower = [&](uint32_t a, uint32_t b) {
      return uint64_t(
                 std::abs(int(a % r.cells % r.nx) - int(b % r.cells % r.nx)) +
                 std::abs(int(a % r.cells / r.nx) - int(b % r.cells / r.nx))) *
                 step_floor(n) +
             (a / r.cells != b / r.cells ? uint64_t(2'000'000 * 100 / r.pitch)
                                         : 0);
    };
    uint64_t bound = UINT64_MAX;
    for (auto s : sources)
      for (auto g : goals)
        bound = std::min(bound, lower(s, g) + terminal_cost(n, g));
    auto consider = [&](std::span<const uint32_t> nodes) {
      ++state->patterns;
      if ((state->patterns & 4095) == 0)
        check();
      uint64_t cost = terminal_cost(n, nodes.back()) + (priced_bends ? bend_price(n, nodes) : 0);
      if (priced_bends && cost >= best.cost)
        return;
      for (size_t i = 1; i < nodes.size(); ++i) {
        auto value = table.segment(nodes[i - 1], nodes[i]);
        if (value == UINT64_MAX)
          return;
        cost += value;
        if (cost >= best.cost)
          return;
      }
      best.cost = cost;
      best.bends.assign(nodes.begin(), nodes.end());
    };
    auto test = [&](uint32_t a, uint32_t b, const std::vector<uint32_t> &head,
                    const std::vector<uint32_t> &tail, bool zigzag) {
      if (a / r.cells != b / r.cells)
        return;
      const auto layer = a / r.cells;
      int ax = int(a % r.cells % r.nx), ay = int(a % r.cells / r.nx),
          bx = int(b % r.cells % r.nx), by = int(b % r.cells / r.nx);
      auto node = [&](int x, int y) {
        return layer * r.cells + uint32_t(y) * r.nx + uint32_t(x);
      };
      auto emit = [&](std::initializer_list<uint32_t> middle) {
        std::array<uint32_t, 12> path{};
        const auto size = head.size() + middle.size() + tail.size();
        require(size <= path.size(), "Global pattern vertex limit exceeded");
        auto end = std::copy(head.begin(), head.end(), path.begin());
        end = std::copy(middle.begin(), middle.end(), end);
        std::copy(tail.begin(), tail.end(), end);
        consider(std::span<const uint32_t>(path.data(), size));
      };
      emit({a, node(bx, ay), b});
      emit({a, node(ax, by), b});
      if (!zigzag || best.cost == bound)
        return;
      for (bool vertical : {false, true}) {
        int av = vertical ? ay : ax, bv = vertical ? by : bx;
        std::vector<int> lanes{av, bv, (av + bv) / 2, (3 * av + bv) / 4,
                               (av + 3 * bv) / 4};
        for (auto offset : {400000, 800000, 1600000}) {
          int d = std::max(1, int(offset / r.pitch));
          lanes.push_back(std::min(av, bv) - d);
          lanes.push_back(std::max(av, bv) + d);
        }
        std::sort(lanes.begin(), lanes.end());
        lanes.erase(std::unique(lanes.begin(), lanes.end()), lanes.end());
        for (auto lane : lanes)
          if (lane >= 0 && lane < int(vertical ? r.ny : r.nx)) {
            if (vertical)
              emit({a, node(ax, lane), node(bx, lane), b});
            else
              emit({a, node(lane, ay), node(lane, by), b});
          }
      }
    };
    // Straight and both L candidates first. Prefix sums make every segment's
    // physical-mask and congestion-cost query O(1), independent of its length.
    for (auto a : sources)
      for (auto b : goals)
        if (lower(a, b) < best.cost)
          test(a, b, {}, {}, false);
    if (best.cost == bound)
      return best;
    for (auto a : sources)
      for (auto b : goals)
        if (lower(a, b) < best.cost)
          test(a, b, {}, {}, true);
    if (best.cost == bound)
      return best;
    struct Exit {
      uint32_t access, node;
      uint64_t rank;
    };
    auto exits = [&](const std::vector<uint32_t> &access,
                     const std::vector<uint32_t> &opposite, uint32_t trunk) {
      std::vector<Exit> result;
      auto add = [&](uint32_t a, uint32_t at) {
        auto pre = (a / r.cells) * r.cells + at;
        auto post = trunk * r.cells + at;
        auto leg = table.segment(a, pre), via = table.segment(pre, post);
        if (leg == UINT64_MAX || via == UINT64_MAX)
          return;
        uint64_t distance = UINT64_MAX;
        for (auto goal : opposite)
          distance = std::min(distance, lower(post, goal));
        result.push_back({a, post, leg + via + distance});
      };
      for (auto a : access) {
        if (a / r.cells == trunk) {
          add(a, a % r.cells);
          continue;
        }
        int x = int(a % r.cells % r.nx), y = int(a % r.cells / r.nx);
        for (auto offset : {400000, 800000, 1200000, 2000000}) {
          int d = std::max(1, int(offset / r.pitch));
          for (auto [dx, dy] : {std::pair{d, 0}, std::pair{-d, 0},
                                std::pair{0, d}, std::pair{0, -d}}) {
            int xx = x + dx, yy = y + dy;
            if (xx >= 0 && yy >= 0 && xx < int(r.nx) && yy < int(r.ny))
              add(a, uint32_t(yy) * r.nx + uint32_t(xx));
          }
        }
      }
      std::sort(result.begin(), result.end(), [](auto a, auto b) {
        return std::pair{a.rank, a.node} < std::pair{b.rank, b.node};
      });
      // Multiple access points may produce the same exit; retain the cheapest.
      std::unordered_set<uint32_t> seen;
      result.erase(
          std::remove_if(result.begin(), result.end(),
                         [&](auto e) { return !seen.insert(e.node).second; }),
          result.end());
      if (result.size() > 8)
        result.resize(8);
      return result;
    };
    // Via-aware patterns use legal short escapes, an L/Z trunk on an alternate
    // layer and a legal entry. They are guides, subject to detailed
    // realization.
    for (uint32_t layer = 0; layer < r.layers.size(); ++layer)
      if (permitted(n, layer * r.cells)) {
        auto from = exits(sources, goals, layer),
             to = exits(goals, sources, layer);
        for (auto a : from)
          for (auto b : to) {
            auto apre = (a.access / r.cells) * r.cells + a.node % r.cells,
                 bpre = (b.access / r.cells) * r.cells + b.node % r.cells;
            test(a.node, b.node, {a.access, apre}, {bpre, b.access}, true);
          }
      }
    return best;
  }
  bool search(uint32_t n, const std::vector<uint32_t> &sources,
              const std::vector<uint32_t> &goals, std::vector<uint32_t> &path,
              uint64_t upper_bound) {
    ++state->searches;
    search_outcome = 4;
    auto &r = *resources;
    w.heap.clear();
    if (++w.generation == 0) {
      std::fill(w.stamp.begin(), w.stamp.end(), 0);
      ++w.generation;
    }
    int minx = INT_MAX, miny = INT_MAX, maxx = 0, maxy = 0;
    for (auto node : sources) {
      int x = int(node % r.cells % r.nx), y = int(node % r.cells / r.nx);
      minx = std::min(minx, x);
      maxx = std::max(maxx, x);
      miny = std::min(miny, y);
      maxy = std::max(maxy, y);
    }
    for (auto node : goals) {
      int x = int(node % r.cells % r.nx), y = int(node % r.cells / r.nx);
      minx = std::min(minx, x);
      maxx = std::max(maxx, x);
      miny = std::min(miny, y);
      maxy = std::max(maxy, y);
    }
    const int halo = int(window_nm / r.pitch) + 1;
    minx = std::max(0, minx - halo);
    miny = std::max(0, miny - halo);
    maxx = std::min(int(r.nx) - 1, maxx + halo);
    maxy = std::min(int(r.ny) - 1, maxy + halo);
    for (auto previous : w.previous_goals)
      w.goal_marker[previous] = 0;
    w.previous_goals = goals;
    for (auto goal : goals)
      w.goal_marker[goal] = 1;
    struct GoalCoordinate {
      int x, y;
      uint32_t layer;
    };
    std::vector<GoalCoordinate> goal_coordinates;
    goal_coordinates.reserve(goals.size());
    for (auto goal : goals)
      goal_coordinates.push_back({int(goal % r.cells % r.nx),
                                  int(goal % r.cells / r.nx), goal / r.cells});
    uint32_t layer_permissions = 0;
    for (uint32_t layer = 0; layer < r.layers.size(); ++layer)
      if (permitted(n, layer * r.cells))
        layer_permissions |= uint32_t(1) << layer;
    // Admissible: no step of this net costs less than step_floor (25 inside its own pads with
    // RAIL_BODY_PCT, else 100).
    const uint32_t floor = step_floor(n);
    auto heuristic = [&](uint32_t a) {
      uint32_t h = UINT32_MAX;
      const auto ax = int(a % r.cells % r.nx), ay = int(a % r.cells / r.nx);
      const auto al = a / r.cells;
      for (auto b : goal_coordinates) {
        const auto dx = std::abs(ax - b.x), dy = std::abs(ay - b.y);
        auto value = uint32_t(dx + dy) * floor;
        if (al != b.layer)
          value += uint32_t(2'000'000 * 100 / r.pitch);
        value += terminal_cost(n, b.layer * r.cells + uint32_t(b.y) * r.nx +
                                      uint32_t(b.x));
        h = std::min(h, value);
      }
      return h;
    };
    auto greater = [](const auto &a, const auto &b) {
      return a.f != b.f ? a.f > b.f : a.g < b.g;
    };
    auto push = [&](uint32_t node, uint32_t g, uint32_t parent) {
      if (w.stamp[node] == w.generation && w.distance[node] <= g)
        return;
      const bool first = w.stamp[node] != w.generation;
      const auto h = first ? heuristic(node) : w.heuristic_field[node];
      // The legal pattern is an upper bound in the same resource and cost model. A label
      // whose admissible estimate g+h reaches that bound cannot improve on it, so it is
      // pruned. This is exact branch-and-bound; it does not weaken the search.
      if (uint64_t(g) + h >= upper_bound) {
        ++state->incumbent_pruned_labels;
        return;
      }
      if (first)
        w.heuristic_field[node] = h;
      w.stamp[node] = w.generation;
      w.distance[node] = g;
      w.parent[node] = parent;
      require(w.heap.size() < 8'000'000,
              "Global search heap memory limit exceeded");
      w.heap.push_back({node, g, g > UINT32_MAX - h ? UINT32_MAX : g + h});
      std::push_heap(w.heap.begin(), w.heap.end(), greater);
    };
    const uint32_t bend_maze = rail_bend_nm && trunk(n) && !light_connection ? uint32_t(bend_cost()) : 0;
    for (auto a : sources)
      push(a, 0, no_node);
    uint32_t expanded = 0;
    bool found = false;
    while (!w.heap.empty()) {
      std::pop_heap(w.heap.begin(), w.heap.end(), greater);
      auto label = w.heap.back();
      w.heap.pop_back();
      auto a = label.node;
      if (label.g != w.distance[a])
        continue;
      if (label.f >= upper_bound)
        continue;
      if (w.goal_marker[a] &&
          uint64_t(label.g) + terminal_cost(n, a) < upper_bound) {
        path.clear();
        for (auto node = a; node != no_node; node = w.parent[node])
          path.push_back(node);
        std::reverse(path.begin(), path.end());
        upper_bound = uint64_t(label.g) + terminal_cost(n, a);
        found = true;
        continue;
      }
      if (++expanded > state->options.connection_expansions) {
        search_outcome = 3;
        return found;
      }
      ++state->expansions;
      if ((state->expansions & 255) == 0)
        check();
      const auto xy = a % r.cells, l = a / r.cells;
      int x = int(xy % r.nx), y = int(xy / r.nx);
      // RAIL_BEND_NM: the label's predecessor gives the direction it arrived from, so a turn
      // is priced without widening the state. A node keeps only its cheapest arrival, so the
      // search is exact for the step costs and a good approximation for the bends.
      const auto from = bend_maze && w.parent[a] != no_node && w.parent[a] / r.cells == l ? int64_t(a) - int64_t(w.parent[a]) : 0;
      auto visit = [&](uint32_t b, uint32_t slot, bool via) {
        const auto step_cost = cost(slot, via) + (from && !via && int64_t(b) - int64_t(a) != from && trunk_slot(n, slot) ? bend_maze : 0);
        if (r.allowed(slot, n) && label.g < UINT32_MAX - step_cost)
          push(b, label.g + step_cost, a);
      };
      auto es = [&](uint32_t axis, uint32_t z, uint32_t other) {
        return rail_slot(n, l, axis, z, other);
      };
      if (x < maxx)
        visit(a + 1, es(0, xy, xy + 1), false);
      if (x > minx)
        visit(a - 1, es(0, xy - 1, xy), false);
      if (y < maxy)
        visit(a + r.nx, es(1, xy, xy + r.nx), false);
      if (y > miny)
        visit(a - r.nx, es(1, xy - r.nx, xy), false);
      if (r.allowed(r.via(xy), n))
        for (uint32_t z = 0; z < r.layers.size(); ++z)
          if (z != l && (layer_permissions & (uint32_t(1) << z)))
            visit(z * r.cells + xy, r.via(xy), true);
    }
    return found;
  }
  // ---- One net, and the negotiation ----
  // route(n) rips net n's slots and plans its whole tree again, connection by connection,
  // attaching each new terminal to the tree built so far. stamp() records which slots of other
  // nets its copper would block. assess() counts conflicts; negotiate() repeats route() over
  // the conflicting nets with rising prices on contested slots.
  void stamp(GlobalNet &net) {
    const auto started = Clock::now();
    auto &r = *resources;
    net.influence.clear();
    if (++w.seen_generation == 0) {
      std::fill(w.seen.begin(), w.seen.end(), 0);
      ++w.seen_generation;
    }
    const auto types = uint32_t(r.classes.size()) * 2 + 1;
    for (auto slot : net.used) {
      const bool via = slot >= r.slots - r.cells;
      const auto block = slot / r.cells, xy = slot % r.cells;
      const auto layer = via ? 0 : (block / 2) % uint32_t(r.layers.size());
      const auto src =
          via ? types - 1
              : (block / (2 * uint32_t(r.layers.size()))) * 2 + block % 2;
      int x = int(xy % r.nx), y = int(xy / r.nx);
      for (auto k : kernels[src]) {
        const int xx = x + k.dx, yy = y + k.dy;
        if (xx < 0 || yy < 0 || xx >= int(r.nx) || yy >= int(r.ny))
          continue;
        const auto at = uint32_t(yy) * r.nx + uint32_t(xx);
        auto add = [&](uint32_t i) {
          if (w.seen[i] != w.seen_generation) {
            w.seen[i] = w.seen_generation;
            net.influence.push_back(i);
            require(w.demand[i] < fixed_owner, "Global demand overflow");
            ++w.demand[i];
          }
        };
        if (k.type + 1 == types)
          add(r.via(at));
        else if (via) {
          for (uint32_t z = 0; z < r.layers.size(); ++z)
            add(r.edge(k.type / 2, z, k.type % 2, at));
        } else
          add(r.edge(k.type / 2, layer, k.type % 2, at));
      }
    }
    state->stamp_s += since(started);
  }
  void route(uint32_t n) {
    auto &net = state->nets[n];
    planning_net = n;
    for (auto slot : net.influence) {
      require(w.demand[slot] > 0, "Global rip-up underflow");
      --w.demand[slot];
    }
    net.influence.clear();
    net.used.clear();
    net.allocations.clear();
    clear_rail_necks(n);
    for (auto i : net.tap_indices)
      state->taps[i].planned = false;
    if (pair_deferred(candidate.db->design->nets()->Get(n)->name()->str()))
      net.topology.clear(), net.outcomes.clear(); // held back until its partner's fat trace is split
    net.missing = uint32_t(net.topology.size());
    std::fill(net.outcomes.begin(), net.outcomes.end(),
              GlobalNet::Connection{});
    if (++w.tree_generation == 0) {
      std::fill(w.tree_stamp.begin(), w.tree_stamp.end(), 0);
      ++w.tree_generation;
    }
    std::vector<uint32_t> tree;
    auto attach = [&](uint32_t node) {
      if (w.tree_stamp[node] != w.tree_generation) {
        w.tree_stamp[node] = w.tree_generation;
        tree.push_back(node);
      }
    };
    // Branch-planned nets start from their entry (branch_start; 0 otherwise) and classify their edges here, on
    // every (re-)plan of the net: the topology is fixed per round and the tree is rebuilt from it in this call.
    const bool branchy = branch_planned(n);
    const uint32_t start = net.start;
    const uint32_t only_layers = branchy ? candidate.db->design->nets()->Get(n)->branch_only_layers() : 0;
    std::vector<uint8_t> leaf_edge, live_edge;
    if (branchy)
      classify(n, leaf_edge, live_edge);
    // A run on a branch-only layer and what joined it: joined only by its own topology descendants (already in its sum)
    // or by edges carrying no current. node -> owner terminal.
    std::map<uint32_t, uint32_t> sealed_nodes;
    std::vector<uint32_t> parent_of;
    for (const auto &[pa, pb] : net.topology) {
      if (parent_of.size() <= std::max(pa, pb))
        parent_of.resize(std::max(pa, pb) + 1, no_node);
      parent_of[pb] = pa;
    }
    auto descends = [&](uint32_t t, uint32_t owner) {
      for (size_t steps = 0; t != no_node && t < parent_of.size() && steps <= parent_of.size(); ++steps, t = parent_of[t])
        if (t == owner)
          return true;
      return false;
    };
    if (!net.access.empty()) {
      if (!net.plane && !net.group_of.empty())
        for (auto i : net.group_members[net.group_of[start]])
          for (auto node : net.access[i])
            attach(node);
      else
        for (auto node : net.access[start < net.access.size() ? start : 0])
          attach(node);
    }
    std::vector<uint32_t> path, best;
    PatternTable table(*this, n);
    // RAIL_LIGHT_PADS: tree nodes laid by light connections. A heavier connection does not
    // join them (a narrow branch cannot carry its current) unless nothing else is reachable;
    // then it is light too.
    std::unordered_set<uint32_t> light_nodes;
    const bool light_net = !light_pad.empty() && rail_net(n) && !net.plane;
    size_t active = SIZE_MAX;
    uint64_t active_start = 0;
    try {
      for (size_t connection = 0; connection < net.topology.size();
           ++connection) {
        auto [a, b] = net.topology[connection];
        active = connection;
        active_start = state->expansions;
        auto &outcome = net.outcomes[connection];
        check();
        std::vector<uint32_t> source = net.access[b];
        std::vector<uint32_t> goal = net.access[a];
        const bool leaf = branchy && connection < leaf_edge.size() && leaf_edge[connection];
        connection_mask = branchy && !leaf ? ~only_layers : ~uint32_t(0);
        auto on_only = [&](uint32_t node) { return ((only_layers >> resources->layers[node / resources->cells]) & 1) != 0; };
        if (branchy && !leaf)   // trunk, entry or 0 A edge: no start on a branch-only layer
          source.erase(std::remove_if(source.begin(), source.end(), on_only), source.end());
        if (source.empty() || goal.empty() || (!net.plane && tree.empty())) {
          outcome.outcome = 2;
          continue;
        }
        auto tree_started = Clock::now();
        bool light = light_net && b < net.terminal_pads.size() && light_pad[net.terminal_pads[b]];
        const auto authored_goal = goal;
        // Attach to a shared net tree, rather than repeatedly routing two-pin
        // MST branches all the way back through already connected geometry.
        // Keep a bounded nearest set per layer plus the authored MST endpoint.
        std::vector<std::pair<uint32_t, uint32_t>> nearest;
        const auto &r = *resources;
        for (bool retry = true; retry;) {
        retry = false;
        goal = authored_goal;
        for (uint32_t l = 0; !net.plane && l < r.layers.size(); ++l) {
          nearest.clear();
          for (auto node : tree)
            if (node / r.cells == l && (light || !light_nodes.count(node))) {
              uint32_t distance = UINT32_MAX;
              for (auto s : source) {
                auto dx = std::abs(int(node % r.cells % r.nx) -
                                   int(s % r.cells % r.nx)),
                     dy = std::abs(int(node % r.cells / r.nx) -
                                   int(s % r.cells / r.nx));
                distance = std::min(distance, uint32_t(dx + dy));
              }
              nearest.push_back({distance, node});
            }
          const auto count = std::min<size_t>(4, nearest.size());
          std::partial_sort(nearest.begin(), nearest.begin() + count,
                            nearest.end());
          for (size_t i = 0; i < count; ++i)
            goal.push_back(nearest[i].second);
        }
        goal.erase(std::remove_if(goal.begin(), goal.end(),
                                  [&](uint32_t node) {
                                    return !net.plane && w.tree_stamp[node] !=
                                                             w.tree_generation;
                                  }),
                   goal.end());
        std::sort(goal.begin(), goal.end());
        goal.erase(std::unique(goal.begin(), goal.end()), goal.end());
        if (!light && !light_nodes.empty()) {
          const auto all = goal;
          goal.erase(std::remove_if(goal.begin(), goal.end(), [&](uint32_t node) { return light_nodes.count(node) != 0; }),
                     goal.end());
          if (goal.empty() && !all.empty())
            light = retry = true; // only light copper to join: this connection is light as well
        }
        }
        if (light != light_connection) {
          light_connection = light;
          table.clear();
        }
        if (branchy) {
          // Never join the tree on a branch-only layer; an edge carrying current never joins a sealed leaf run.
          const bool carries = connection < live_edge.size() && live_edge[connection];
          goal.erase(std::remove_if(goal.begin(), goal.end(), [&](uint32_t node) {
                       const auto seal = sealed_nodes.find(node);
                       return on_only(node) || (carries && seal != sealed_nodes.end() && !descends(b, seal->second));
                     }), goal.end());
          if (source.empty() || goal.empty()) {
            outcome.outcome = 2;
            state->tree_s += since(tree_started);
            continue;
          }
        }
        state->tree_s += since(tree_started);
        const auto before = state->expansions;
        const auto pattern_started = Clock::now();
        auto proposal = patterns(n, source, goal, table);
        state->patterns_s += since(pattern_started);
        uint64_t best_cost = proposal.cost;
        best = std::move(proposal.bends);
        uint64_t base = 0;
        if (!best.empty())
          base = state->nets[n].plane ? uint64_t(2'000'000 * 100 / r.pitch) : 0;
        for (size_t i = 1; i < best.size(); ++i) {
          auto a = best[i - 1], b = best[i];
          if (a / r.cells != b / r.cells)
            base += uint64_t(2'000'000 * 100 / r.pitch);
          else
            base += uint64_t(std::abs(int(a % r.cells % r.nx) -
                                      int(b % r.cells % r.nx)) +
                             std::abs(int(a % r.cells / r.nx) -
                                      int(b % r.cells / r.nx))) *
                    100;
        }
        base += bend_price(n, best);
        // Patterns with no dynamic penalty need no maze search. Otherwise use a
        // bounded, fair search and retain the pattern if its budget runs out.
        bool from_maze = false;
        if (best.empty() || best_cost > base) {
          const auto maze_started = Clock::now();
          if (search(n, source, goal, path, best_cost)) {
            uint64_t score = terminal_cost(n, path.back());
            for (size_t i = 1; i < path.size(); ++i)
              score += cost(edge_slot(n, path[i - 1], path[i]),
                            path[i - 1] / resources->cells !=
                                path[i] / resources->cells);
            score += bend_price(n, path);
            if (score < best_cost) {
              best = path;
              best_cost = score;
              from_maze = true;
            }
          }
          state->maze_s += since(maze_started);
        }
        outcome.expansions = state->expansions - before;
        if (best.empty()) {
          outcome.outcome = search_outcome;
          continue;
        }
        outcome.outcome = 1;
        if (from_maze)
          ++state->maze_connections;
        else
          ++state->pattern_connections;
        --net.missing;
        if (net.plane) {
          auto &tap = state->taps[net.tap_indices[connection]];
          auto at = r.point(best.back());
          tap.x = int64_t(at.x);
          tap.y = int64_t(at.y);
          tap.planned = true;
          net.used.push_back(r.via(best.back() % r.cells));
          // A net does not conflict with itself in the demand model, but two
          // of its taps still need drill spacing. Remove sink candidates of the
          // remaining taps that this via now makes illegal.
          const auto rules = candidate.db->design->rules();
          const gg::Real reach = gg::Real(rules->via_drill_nm()) +
                                 std::max(rules->hole_clearance_nm(), rules->pad_hole_clearance_nm()) + 2;
          const auto sx = int(best.back() % r.cells % r.nx), sy = int(best.back() % r.cells / r.nx);
          for (size_t k = connection + 1; k < net.topology.size(); ++k) {
            auto &sinks = net.access[net.topology[k].first];
            sinks.erase(std::remove_if(sinks.begin(), sinks.end(), [&](uint32_t node) {
              const auto dx = gg::Real(int(node % r.cells % r.nx) - sx) * r.pitch,
                         dy = gg::Real(int(node % r.cells / r.nx) - sy) * r.pitch;
              return dx * dx + dy * dy < reach * reach;
            }), sinks.end());
          }
        }
        // Materialize only the winning pattern. Thousands of alternatives were
        // checked using a handful of prefix queries rather than walking cells.
        path.clear();
        path.push_back(best.front());
        for (size_t i = 1; i < best.size(); ++i) {
          auto current = path.back(), target = best[i];
          if (current / r.cells != target / r.cells) {
            path.push_back(target);
            continue;
          }
          const int64_t step =
              current % r.nx != target % r.nx
                  ? (target > current ? 1 : -1)
                  : (target > current ? int64_t(r.nx) : -int64_t(r.nx));
          while (current != target) {
            current = uint32_t(int64_t(current) + step);
            path.push_back(current);
          }
        }
        // Rail options: where the path necked, its plan cost and length, and light copper.
        if (rail_cost && !light_connection) {
          const auto marked = rail_cells[n].size();
          mark_rail_necks(n, path);
          if (rail_cells[n].size() != marked)
            table.clear();
        }
        if (rail) {
          uint64_t price = net.plane ? step_cost(r.via(path.back() % r.cells), true) : 0, length = 0;
          for (size_t i = 1; i < path.size(); ++i) {
            const bool via = path[i - 1] / r.cells != path[i] / r.cells;
            price += step_cost(edge_slot(n, path[i - 1], path[i]), via);
            length += via ? 0 : uint64_t(r.pitch);
          }
          outcome.cost = price + bend_price(n, path);
          outcome.length_nm = length;
        }
        if (light_connection) {
          light_nodes.insert(path.begin(), path.end());
          light_nodes.insert(source.begin(), source.end());
        }
        for (auto node : path)
          attach(node);
        for (auto node : source)
          attach(node);
        if (branchy && !path.empty()) {
          const auto joined = sealed_nodes.find(path.back());
          const bool on = std::any_of(path.begin(), path.end(), on_only);
          if (on || joined != sealed_nodes.end()) {
            const uint32_t owner = on ? b : joined->second;   // a descendant's join stays in the owner's sum
            for (auto node : path)
              sealed_nodes.emplace(node, owner);
            for (auto node : source)
              sealed_nodes.emplace(node, owner);
          }
        }
        if (!net.plane && !net.group_of.empty() && b < net.group_of.size())
          for (auto i : net.group_members[net.group_of[b]])
            for (auto node : net.access[i])
              attach(node);
        for (size_t i = 1; i < path.size(); ++i)
          net.used.push_back(edge_slot(n, path[i - 1], path[i]));
        if (emit_allocations && !path.empty()) {
          // Ordered centerline: source pad centre, planned nodes, then the goal
          // pad centre (or the plane layer for a tap). Tree attachments end on
          // already planned copper of the same net, which commit() contacts.
          ExactAllocation allocation{0, n, net.terminal_pads[b], no_node, {}};
          auto point = [&](uint32_t node) {
            auto at = r.point(node % r.cells);
            return RoutePoint{{int64_t(at.x), int64_t(at.y)}, r.layers[node / r.cells]};
          };
          const auto source_pad = b < net.entry.size() ? net.entry[b] : candidate.pad(net.terminal_pads[b]);
          allocation.path.push_back({source_pad, point(path.front()).layer});
          const bool wide = trunk(n);
          if (wide) {
            allocation.trunk_nm = r.classes[r.trunk_class[n]].width;
            allocation.narrow.push_back(1);
          }
          for (auto node : path) {
            allocation.path.push_back(point(node));
            if (wide)
              allocation.narrow.push_back(uint8_t(light_connection || neck[n][node % r.cells] != 0));
          }
          if (net.plane) {
            const auto &tap = state->taps[net.tap_indices[connection]];
            allocation.path.push_back(
                {allocation.path.back().point, candidate.db->design->planes()->Get(tap.plane)->layer()});
          } else {
            const auto &goal_access = net.access[a];
            if (std::find(goal_access.begin(), goal_access.end(), path.back()) != goal_access.end()) {
              allocation.b = net.terminal_pads[a];
              allocation.path.push_back({a < net.entry.size() ? net.entry[a] : candidate.pad(net.terminal_pads[a]), point(path.back()).layer});
              if (wide)
                allocation.narrow.push_back(1);
            } else
              allocation.b = net.terminal_pads[a];
          }
          net.allocations.push_back(std::move(allocation));
        }
      }
    } catch (const GlobalStop &) {
      connection_mask = ~uint32_t(0);
      light_connection = false;
      if (active < net.outcomes.size() && net.outcomes[active].outcome == 0) {
        net.outcomes[active].outcome = 5;
        net.outcomes[active].expansions = state->expansions - active_start;
      }
      std::sort(net.used.begin(), net.used.end());
      net.used.erase(std::unique(net.used.begin(), net.used.end()),
                     net.used.end());
      stamp(net);
      throw;
    }
    connection_mask = ~uint32_t(0);
    light_connection = false;
    if (rail_cost && emit_allocations && trunk(n))
      refresh_narrow_flags(net, n);
    std::sort(net.used.begin(), net.used.end());
    net.used.erase(std::unique(net.used.begin(), net.used.end()),
                   net.used.end());
    stamp(net);
  }
  void assess() {
    state->missing = state->conflicts = state->conflict_nets = 0;
    for (auto &net : state->nets) {
      net.conflicts = 0;
      for (auto slot : net.used)
        if (w.demand[slot] > 1)
          ++net.conflicts;
      state->missing += net.missing;
      state->conflicts += net.conflicts;
      state->conflict_nets += net.conflicts > 0;
    }
  }
  // negotiate() plans with net order 0 (a seeded shuffle within declared priority); with
  // RAIL_ORDERS=N it plans N orders from a clean workspace each and keeps the cheapest plan
  // (negotiate_orders). negotiate_order() is one PathFinder negotiation in a given order.
  std::vector<uint32_t> net_order(uint32_t index) const {
    const auto nets = candidate.db->design->nets();
    std::vector<uint32_t> order(state->nets.size());
    std::iota(order.begin(), order.end(), 0);
    std::mt19937_64 rng(index < 3 ? state->options.seed
                                  : state->options.seed ^ (0x9E3779B97F4A7C15ull * index));
    std::shuffle(order.begin(), order.end(), rng);
    auto priority = [&](uint32_t a, uint32_t b) { return nets->Get(a)->priority() > nets->Get(b)->priority(); };
    std::stable_sort(order.begin(), order.end(), priority);
    if (index == 1 || index == 2) {
      // Trunk nets first (within declared priority), by the current at their root.
      std::vector<double> amps(order.size(), 0);
      for (uint32_t n = 0; n < amps.size(); ++n)
        amps[n] = root_amps(n);
      std::stable_sort(order.begin(), order.end(), [&](uint32_t a, uint32_t b) {
        if (nets->Get(a)->priority() != nets->Get(b)->priority())
          return priority(a, b);
        if (rail_net(a) != rail_net(b))
          return rail_net(a);
        if (!rail_net(a))
          return false;
        return index == 1 ? amps[a] > amps[b] : amps[a] < amps[b];
      });
    }
    return order;
  }
  // The peak current at a net's root pin (Net.branch_root), or its largest pin current.
  double root_amps(uint32_t n) const {
    const auto net = candidate.db->design->nets()->Get(n);
    if (!net->branches())
      return 0;
    if (net->branch_root() >= 0)
      if (const auto pin = branch_pin(n, uint32_t(net->branch_root())))
        return peak_of(pin);
    double peak = 0;
    for (auto b : *net->branches())
      peak = std::max(peak, peak_of(b));
    return peak;
  }
  uint64_t plan_cost() const {
    uint64_t total = 0;
    for (const auto &net : state->nets)
      for (const auto &c : net.outcomes)
        if (c.outcome == 1)
          total += c.cost;
    return total;
  }
  void negotiate() {
    auto t = Clock::now();
    if (rail_orders > 1)
      negotiate_orders();
    else
      negotiate_order(net_order(0));
    if (rail) {
      state->plan_cost = plan_cost();
      if (state->order_costs.empty()) {
        state->orders_tried = 1;
        state->order_costs.push_back(state->plan_cost);
        state->order_missing.push_back(state->missing);
        state->order_conflicts.push_back(state->conflicts);
      }
      rail_report();
    }
    state->hard_widths = hard_widths;
    for (uint32_t n = 0; n < state->nets.size(); ++n)
      if (trunk(n) && hard(n) && state->nets[n].missing)
        ++state->trunk_unplanned, state->trunk_unplanned_nets.push_back(n);
    state->routing_s = since(t);
  }
  // RAIL_ORDERS: each order starts from the state topology() left (terminals, access, no
  // paths), the pad necks and an empty demand and history, so the plans differ only by the
  // order. Kept: the lowest (missing, conflicts, plan cost); the first of equals. Work
  // counters (expansions, iterations) add up over all orders. An order is not started when the
  // previous one's duration would overrun the deadline, nor after a budget stop.
  void negotiate_orders() {
    const auto clean_nets = state->nets;
    const auto clean_taps = state->taps;
    const auto clean_neck = neck;
    struct Kept {
      std::tuple<uint32_t, uint32_t, uint64_t> score{UINT32_MAX, UINT32_MAX, UINT64_MAX};
      std::vector<GlobalNet> nets;
      std::vector<PlaneTap> taps;
      std::vector<std::vector<uint8_t>> neck;
      std::vector<std::vector<uint32_t>> rail_cells;
      std::vector<uint8_t> narrow_net;
      uint32_t narrowed = 0, local_necks = 0;
      std::string termination;
    } kept;
    for (uint32_t k = 0; k < rail_orders; ++k) {
      const auto order_started = Clock::now();
      if (k) {
        if (state->termination == "deadline" || state->termination == "expansion-budget")
          break;
        state->nets = clean_nets;
        state->taps = clean_taps;
        neck = clean_neck;
        for (auto &cells : rail_cells)
          cells.clear();
        std::fill(narrow_net.begin(), narrow_net.end(), 0);
        std::fill(w.demand.begin(), w.demand.end(), 0);
        std::fill(w.history.begin(), w.history.end(), 0);
        state->narrowed_nets = state->local_necks = 0;
        state->termination = "iteration-limit";
      }
      negotiate_order(net_order(k));
      ++state->orders_tried;
      const auto score = std::tuple{state->missing, state->conflicts, plan_cost()};
      state->order_costs.push_back(std::get<2>(score));
      state->order_missing.push_back(state->missing);
      state->order_conflicts.push_back(state->conflicts);
      if (score < kept.score) {
        kept.score = score;
        kept.nets = state->nets;
        kept.taps = state->taps;
        kept.neck = neck;
        kept.rail_cells = rail_cells;
        kept.narrow_net = narrow_net;
        kept.narrowed = state->narrowed_nets;
        kept.local_necks = state->local_necks;
        kept.termination = state->termination;
        state->order_kept = k;
      }
      const auto elapsed = since(order_started);
      if (Clock::now() + std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(elapsed)) >= deadline)
        break;
    }
    const bool budget_stop = state->termination == "deadline" || state->termination == "expansion-budget";
    const auto stop = state->termination;
    state->nets = std::move(kept.nets);
    state->taps = std::move(kept.taps);
    neck = std::move(kept.neck);
    rail_cells = std::move(kept.rail_cells);
    narrow_net = std::move(kept.narrow_net);
    state->narrowed_nets = kept.narrowed;
    state->local_necks = kept.local_necks;
    // A budget stop is reported even when an earlier, finished order is kept.
    state->termination = budget_stop ? stop : kept.termination;
    std::fill(w.demand.begin(), w.demand.end(), 0);
    for (auto &net : state->nets)
      for (auto slot : net.influence)
        ++w.demand[slot];
    assess();
  }
  // Rail report items of the kept plan: neck cells added by RAIL_COST, and connections whose
  // planned length exceeds twice the Manhattan distance of their two pads plus 5 mm.
  void rail_report() {
    state->rail_necks = 0;
    for (const auto &marks : neck)
      state->rail_necks += uint32_t(std::count(marks.begin(), marks.end(), uint8_t(2)));
    state->strained.clear();
    for (uint32_t n = 0; n < state->nets.size(); ++n) {
      const auto &net = state->nets[n];
      if (net.plane)
        continue;
      for (size_t i = 0; i < net.topology.size() && i < net.outcomes.size(); ++i) {
        const auto [a, b] = net.topology[i];
        if (net.outcomes[i].outcome != 1 || a >= net.terminal_pads.size() || b >= net.terminal_pads.size())
          continue;
        const auto pa = candidate.pad(net.terminal_pads[a]), pb = candidate.pad(net.terminal_pads[b]);
        const auto reference = uint64_t(2 * (std::abs(pa.x - pb.x) + std::abs(pa.y - pb.y)) + 5'000'000);
        if (net.outcomes[i].length_nm > reference)
          state->strained.push_back({n, net.terminal_pads[a], net.terminal_pads[b], net.outcomes[i].length_nm, reference});
      }
    }
  }
  void negotiate_order(std::vector<uint32_t> order) {
    // A full first sweep is required for a meaningful coverage measurement.
    for (auto &net : state->nets)
      net.missing = uint32_t(net.topology.size());
    std::vector<GlobalNet> best;
    std::vector<PlaneTap> best_taps;
    std::pair<uint32_t, uint32_t> best_score{UINT32_MAX, UINT32_MAX};
    uint32_t plateau = 0;
    try {
      for (uint32_t iteration = 0; iteration < state->options.iterations;
           ++iteration) {
        // RAIL_BEND_NM: a contested slot costs at least a bend from the first sweep on.
        // Otherwise a trunk crosses another net to save a few bends while congestion is still
        // cheap, the other net detours into the space it would have needed, and since only
        // conflicting nets are planned again the crossing can stay for good.
        present = 300 + iteration * 400 + (rail_bend_nm ? uint32_t(bend_cost()) : 0);
        for (auto n : order)
          if (iteration == 0 || state->nets[n].conflicts ||
              state->nets[n].missing) {
            route(n);
            // No legal path at trunk width: the whole net falls back to its
            // minimum width. Connecting the net comes before making it wide.
            if (trunk(n) && state->nets[n].missing && !hard(n)) {
              narrow_net[n] = 1;
              ++state->narrowed_nets;
              route(n);
            }
          }
        ++state->iterations;
        assess();
        auto score = std::pair{state->missing, state->conflicts};
        if (score < best_score) {
          best_score = score;
          best = state->nets;
          best_taps = state->taps;
          plateau = 0;
        } else
          ++plateau;
        if (!state->missing && !state->conflicts) {
          state->termination = "global-converged";
          break;
        }
        if (plateau >= plateau_limit) {
          // Width is a soft goal: before giving up, trunk nets neck down
          // around the resources they still contest and negotiation resumes.
          bool necked = false;
          const auto &r = *resources;
          for (uint32_t n = 0; n < state->nets.size(); ++n)
            if (trunk(n) && state->nets[n].conflicts && !hard(n))
              for (auto slot : state->nets[n].used)
                if (w.demand[slot] > 1) {
                  const auto xy = slot % r.cells;
                  if (neck[n][xy])
                    continue;
                  const auto at = r.point(xy);
                  mark_neck(n, at.x, at.y, gg::Real(neck_nm));
                  ++state->local_necks;
                  necked = true;
                }
          if (!necked) {
            state->termination = "plateau";
            break;
          }
          plateau = 0;
        }
        for (const auto &net : state->nets)
          for (auto slot : net.used)
            if (w.demand[slot] > 1)
              w.history[slot] =
                  uint8_t(std::min(255, int(w.history[slot]) + 1));
        std::stable_sort(
            order.begin(), order.end(), [&](uint32_t a, uint32_t b) {
              return state->nets[a].conflicts > state->nets[b].conflicts;
            });
        check();
      }
    } catch (const GlobalStop &) {
    }
    assess();
    if (!best.empty() &&
        best_score < std::pair{state->missing, state->conflicts}) {
      state->nets = std::move(best);
      state->taps = std::move(best_taps);
      std::fill(w.demand.begin(), w.demand.end(), 0);
      for (auto &net : state->nets)
        for (auto slot : net.influence)
          ++w.demand[slot];
      assess();
    }
  }
  // ---- Results ----
  // guides() merges each net's used slots into rectangles per layer (state->guides);
  // publish_allocations() orders the planned paths for the router.
  void guides() {
    auto t = Clock::now();
    auto &r = *resources;
    for (uint32_t n = 0; n < state->nets.size(); ++n) {
      auto used = state->nets[n].used;
      // Vertical runs need column-major order to compact into useful guides.
      std::sort(used.begin(), used.end(), [&](uint32_t a, uint32_t b) {
        if (a / r.cells != b / r.cells)
          return a < b;
        if (a < r.slots - r.cells && (a / r.cells) % 2) {
          auto ax = a % r.cells % r.nx, bx = b % r.cells % r.nx;
          if (ax != bx)
            return ax < bx;
        }
        return a < b;
      });
      for (size_t i = 0; i < used.size();) {
        auto slot = used[i], block = slot / r.cells, xy = slot % r.cells;
        bool via = slot >= r.slots - r.cells;
        bool conflict = w.demand[slot] > 1;
        auto a = r.point(xy), b = a;
        uint32_t layer =
            via ? UINT32_MAX
                : r.layers[(block / 2) % uint32_t(r.layers.size())];
        auto axis = block % 2;
        uint32_t end = xy;
        ++i;
        if (!via) {
          const auto step = axis ? r.nx : 1;
          while (i < used.size() && used[i] / r.cells == block &&
                 used[i] % r.cells == end + step &&
                 (w.demand[used[i]] > 1) == conflict) {
            end += step;
            ++i;
          }
          b = r.point(end);
          if (axis)
            b.y += r.pitch;
          else
            b.x += r.pitch;
        }
        state->guides.push_back({n, layer, int64_t(a.x), int64_t(a.y),
                                 int64_t(b.x), int64_t(b.y), via, conflict});
      }
    }
    state->guides_s = since(t);
    state->workspace_bytes = w.bytes();
    state->prefix_lines = prefix_lines;
    state->pattern_peak_bytes = pattern_peak_bytes;
    state->total_s = since(start);
  }
  // Order allocations for exact realization: conflict-free nets first (their
  // copper is the negotiated answer), contested nets last (exact predicates
  // arbitrate; losers fall back to the guided maze). Plane taps keep b = none.
  void publish_allocations() {
    state->allocations.clear();
    state->evicted_nets.clear();
    if (resources->evictable) {
      std::set<uint32_t> evicted;
      for (uint32_t n = 0; n < state->nets.size(); ++n)
        for (auto slot : state->nets[n].used) {
          const auto owner = resources->copper_owner[slot];
          // Plane nets keep their taps: ripping copper of a plane net trades one open
          // connection for an island in the plane.
          if (owner != free_owner && owner != fixed_owner && owner != n &&
              !state->nets[owner].plane)
            evicted.insert(owner);
        }
      state->evicted_nets.assign(evicted.begin(), evicted.end());
    }
    if (!emit_allocations)
      return;
    std::vector<uint32_t> order(state->nets.size());
    std::iota(order.begin(), order.end(), 0);
    // Eviction replans: the nets that were still open realize before the
    // nets whose copper was ripped for them, so a residual conflict costs the
    // evicted net (which gets another round), not the straggler.
    std::vector<uint8_t> ripped(state->nets.size());
    if (incremental)
      for (auto n : routing_invalidated_nets(candidate))
        if (n < ripped.size())
          ripped[n] = 1;
    std::stable_sort(order.begin(), order.end(), [&](uint32_t x, uint32_t y) {
      const auto &a = state->nets[x], &b = state->nets[y];
      // Ripped nets go last even when they left the plan conflict-free: the
      // conflict is attributed to whichever net routed the shared slot last.
      if (ripped[x] != ripped[y])
        return !ripped[x];
      if ((a.conflicts > 0) != (b.conflicts > 0))
        return a.conflicts == 0;
      return candidate.db->design->nets()->Get(x)->priority() >
             candidate.db->design->nets()->Get(y)->priority();
    });
    uint32_t task = 0;
    for (auto n : order)
      for (auto allocation : state->nets[n].allocations) {
        allocation.task = task++;
        if (state->nets[n].plane)
          allocation.b = no_node;
        state->allocations.push_back(std::move(allocation));
      }
  }
};

// ---- Part 5: report and accessors ----
// global_report() is the JSON summary of a plan. The functions after it give the router
// read-only access to the stored plan (declared in engine.hpp).
std::string global_report(const GlobalState &s) {
  if (!s.coordinated_report.empty())
    return s.coordinated_report;
  std::ostringstream out;
  out << std::setprecision(10);
  out << "{\"status\":\"global-guides-only\",\"termination\":\""
      << s.termination << "\",\"resource_key\":\"" << s.resource_key
      << "\",\"pose_digest\":\"" << s.pose_digest << "\",\"evaluator_key\":\""
      << PCBDC_BUILD_FINGERPRINT << "\",\"cache\":\"" << s.cache
      << "\",\"grid_nm\":" << s.options.grid_nm
      << ",\"seed\":" << s.options.seed << ",\"required_pads\":" << s.required
      << ",\"grid_access_missing_pads\":" << s.access_missing
      << ",\"unplanned_connections\":" << s.missing
      << ",\"conflicting_centerline_resources\":" << s.conflicts
      << ",\"conflicting_nets\":" << s.conflict_nets
      << ",\"iterations_completed\":" << s.iterations
      << ",\"expansions\":" << s.expansions << ",\"patterns\":" << s.patterns
      << ",\"searches\":" << s.searches
      << ",\"incumbent_pruned_labels\":" << s.incumbent_pruned_labels
      << ",\"pattern_connections\":" << s.pattern_connections
      << ",\"maze_connections\":" << s.maze_connections
      << ",\"prefix_lines_built\":" << s.prefix_lines
      << ",\"pattern_prefix_peak_bytes\":" << s.pattern_peak_bytes
      << ",\"guide_segments\":" << s.guides.size()
      << ",\"exact_allocations\":" << s.allocations.size()
      << ",\"evicted_nets\":[" << [&] { std::string out; for (size_t i = 0; i < s.evicted_nets.size(); ++i) out += (i ? "," : "") + std::to_string(s.evicted_nets[i]); return out; }() << ']'
      << ",\"trunk_nets\":" << s.trunk_nets << ",\"narrowed_nets\":" << s.narrowed_nets
      << ",\"local_necks\":" << s.local_necks << ",\"hard_widths\":" << (s.hard_widths ? "true" : "false")
      << ",\"trunk_unplanned\":" << s.trunk_unplanned << ",\"escape_terminals\":" << s.escape_terminals
      << ",\"trunk_unplanned_nets\":[" << [&] { std::string out; for (size_t i = 0; i < s.trunk_unplanned_nets.size(); ++i) out += (i ? "," : "") + std::to_string(s.trunk_unplanned_nets[i]); return out; }() << ']'
      << [&] {
           // Rail keys only when a RAIL_* option was set, so other reports keep their keys.
           if (!s.rail)
             return std::string();
           std::ostringstream o;
           o << ",\"plan_cost\":" << s.plan_cost << ",\"plan_orders\":{\"tried\":" << s.orders_tried
             << ",\"kept\":" << s.order_kept << ",\"costs\":[";
           for (size_t i = 0; i < s.order_costs.size(); ++i)
             o << (i ? "," : "") << s.order_costs[i];
           o << "],\"unplanned\":[";
           for (size_t i = 0; i < s.order_missing.size(); ++i)
             o << (i ? "," : "") << s.order_missing[i];
           o << "],\"conflicts\":[";
           for (size_t i = 0; i < s.order_conflicts.size(); ++i)
             o << (i ? "," : "") << s.order_conflicts[i];
           o << "]},\"strained\":[";
           for (size_t i = 0; i < s.strained.size(); ++i) {
             const auto &c = s.strained[i];
             o << (i ? "," : "") << "{\"net\":" << c.net << ",\"a\":" << c.a << ",\"b\":" << c.b
               << ",\"length_nm\":" << c.length_nm << ",\"reference_nm\":" << c.reference_nm << '}';
           }
           o << "],\"rail_necks\":" << s.rail_necks;
           return o.str();
         }()
      << ",\"plane_taps\":" << s.taps.size() << ",\"plane_taps_planned\":"
      << std::count_if(s.taps.begin(), s.taps.end(),
                       [](auto t) { return t.planned; })
      << ",\"resource_bytes\":" << s.resource_bytes
      << ",\"workspace_bytes\":" << s.workspace_bytes
      << ",\"timing_s\":{\"resources\":" << s.resources_s
      << ",\"placement_audit\":" << s.placement_audit_s
      << ",\"pin_access\":" << s.access_s << ",\"topology\":" << s.topology_s
      << ",\"negotiation\":" << s.routing_s << ",\"guides\":" << s.guides_s
      << ",\"total\":" << s.total_s
      << "},\"negotiation_subtiming_s\":{\"patterns\":" << s.patterns_s
      << ",\"maze\":" << s.maze_s << ",\"tree_targets\":" << s.tree_s
      << ",\"demand_stamping\":" << s.stamp_s
      << "},\"model\":{\"capacity\":\"width-clearance-coupled-edge-exclusion\","
         "\"topology\":\"manhattan-mst\",\"via_clearance\":\"conservative-"
         "maximum-net-clearance\",\"reference_planes\":\"local-negotiated-taps-"
         "fill-unverified\",\"maze_window_halo_mm\":5,"
         "\"grid_access_candidates_per_layer\":4,\"retained_copper\":"
         "\"replaceable-full-plan-proposal\",\"detailed_legality_"
         "verified\":false}}";
  return out.str();
}
const std::vector<Guide> &routing_guides(const Candidate &c) {
  require(c.global_plan && c.global_plan->pose_digest == c.pose_digest(),
          "Missing or stale global plan");
  return c.global_plan->guides;
}
const std::vector<ExactAllocation> &exact_allocations(const Candidate &c) {
  (void)routing_guides(c);
  return c.global_plan->allocations;
}
std::string global_retained_seed(const Candidate &c) {
  (void)routing_guides(c);
  return c.global_plan->retained_seed;
}
const std::vector<PlaneTap> &plane_taps(const Candidate &c) {
  (void)routing_guides(c);
  return c.global_plan->taps;
}
std::string global_identity(const Candidate &c) {
  Hash h;
  const auto seed = global_retained_seed(c);
  h.add(seed.data(), seed.size());
  if (!c.global_plan->rail_key.empty())
    h.add(c.global_plan->rail_key.data(), c.global_plan->rail_key.size());
  for (auto g : routing_guides(c)) {
    for (auto value : {int64_t(g.net), int64_t(g.layer), g.x1, g.y1, g.x2, g.y2,
                       int64_t(g.via), int64_t(g.conflict)})
      h.integer(uint64_t(value));
  }
  for (auto t : plane_taps(c)) {
    for (auto v : {int64_t(t.net), int64_t(t.pad), int64_t(t.plane), t.x, t.y,
                   int64_t(t.direct), int64_t(t.planned)})
      h.integer(uint64_t(v));
  }
  for (const auto &a : exact_allocations(c)) {
    for (auto v : {a.task, a.net, a.a, a.b})
      h.integer(v);
    for (auto p : a.path)
      for (auto v : {p.point.x, p.point.y, int64_t(p.layer)})
        h.integer(uint64_t(v));
  }
  return h.finish();
}
} // namespace pcbdc::native

// ---- Part 6: the coordinated planner ----
// Included here, not at the top: both files use GlobalResources, GlobalState, GlobalPlanner and
// Clock as defined above.
#include "channels.hpp"
#include "coordinated.hpp"

// ---- Part 7: exported functions ----
// The coordinated entry points construct coordinated::Planner; pcbdc_global_plan and
// plan_realize_impl (behind pcbdc_global_plan_realize and pcbdc_global_plan_evict) drive a
// GlobalPlanner directly. Each stores the resulting GlobalState in the candidate.
// PLAN_POWER_WIDTHS and HARD_WIDTH_NETS: trunk classes for power nets, and which hold their width.
static void read_width_options(GlobalPlanner &planner) {
  if (const char *widths = pcbdc::option("PLAN_POWER_WIDTHS"))
    planner.plan_widths = std::atoi(widths) != 0, planner.hard_widths = std::atoi(widths) == 2 && (!pcbdc::option("HARD_WIDTH_FLOOR_PCT") || std::atoi(pcbdc::option("HARD_WIDTH_FLOOR_PCT")) >= 100);
  if (const char *names = pcbdc::option("HARD_WIDTH_NETS"))
    planner.hard_names = "," + std::string(names) + ",";
}
extern "C" {
const char *pcbdc_coordinated_plan_mode(pcbdc_candidate *c, pcbdc_global_options options,
    const char *directory, uint32_t retain, uint32_t negotiated, uint32_t diagnostic_mode) {
  return guard([&]() -> const char * {
    require(c && retain <= 1 && negotiated <= 1 && diagnostic_mode <= 2,
            "Invalid planner diagnostics policy");
    require((options.grid_nm == 100'000 || options.grid_nm == 200'000) &&
                std::isfinite(options.seconds) && options.seconds > 0 && options.seconds <= 3600 &&
                options.expansion_budget > 0 && options.expansion_budget <= 100'000'000 &&
                options.iterations > 0 && options.iterations <= 100 &&
                options.connection_expansions > 0 && options.connection_expansions <= 1'000'000,
            "Invalid coordinated routing options");
    coordinated::Planner planner(c->value, options, retain != 0, negotiated != 0, diagnostic_mode);
    c->value.global_plan = planner.run(directory);
    response = global_report(*c->value.global_plan);
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_global_summary(const pcbdc_candidate *c) {
  return guard([&]() -> const char * {
    require(c && c->value.global_plan, "No global plan");
    const auto &s = *c->value.global_plan;
    require(s.pose_digest == c->value.pose_digest(), "Global plan invalidated by placement change");
    response = "{\"report\":" + global_report(s) +
        ",\"diagnostic_detail\":\"summary\",\"iterations\":" +
        (s.coordinated_summary.empty() ? "[]" : s.coordinated_summary) + "}";
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_negotiated_plan(pcbdc_candidate *c, pcbdc_global_options options,
                              const char *directory, uint32_t retain) {
  return guard([&]() -> const char * {
    require(c && retain <= 1, "Invalid negotiated candidate/retained mode");
    require((options.grid_nm == 100'000 || options.grid_nm == 200'000) &&
                std::isfinite(options.seconds) && options.seconds > 0 &&
                options.seconds <= 3600 && options.expansion_budget > 0 &&
                options.expansion_budget <= 100'000'000 &&
                options.iterations > 0 && options.iterations <= 100 &&
                options.connection_expansions > 0 &&
                options.connection_expansions <= 1'000'000,
            "Invalid negotiated routing options");
    coordinated::Planner planner(c->value, options, retain != 0, true);
    c->value.global_plan = planner.run(directory);
    response = global_report(*c->value.global_plan);
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_coordinated_plan(pcbdc_candidate *c, pcbdc_global_options options,
                                const char *directory) {
  return guard(
      [&]() -> const char * {
        require(c, "Null candidate");
        require((options.grid_nm == 100'000 || options.grid_nm == 200'000) &&
                    std::isfinite(options.seconds) && options.seconds > 0 &&
                    options.seconds <= 3600 && options.expansion_budget > 0 &&
                    options.expansion_budget <= 100'000'000 &&
                    options.iterations > 0 && options.iterations <= 100,
                "Invalid coordinated routing options");
        coordinated::Planner planner(c->value, options);
        c->value.global_plan = planner.run(directory);
        response = global_report(*c->value.global_plan);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_coordinated_replan(pcbdc_candidate *c, pcbdc_global_options options,
                                  const char *directory) {
  return guard(
      [&]() -> const char * {
        require(c, "Null candidate");
        require((options.grid_nm == 100'000 || options.grid_nm == 200'000) &&
                    std::isfinite(options.seconds) && options.seconds > 0 &&
                    options.seconds <= 3600 && options.expansion_budget > 0 &&
                    options.expansion_budget <= 100'000'000 &&
                    options.iterations > 0 && options.iterations <= 100,
                "Invalid coordinated routing options");
        coordinated::Planner planner(c->value, options, true);
        c->value.global_plan = planner.run(directory);
        response = global_report(*c->value.global_plan);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_global_plan(pcbdc_candidate *c, pcbdc_global_options options,
                           const char *directory) {
  return guard(
      [&]() -> const char * {
        require(c, "Null candidate");
        require((options.grid_nm == 100'000 || options.grid_nm == 200'000) &&
                    std::isfinite(options.seconds) && options.seconds > 0 &&
                    options.seconds <= 3600 && options.expansion_budget > 0 &&
                    options.expansion_budget <= 100'000'000 &&
                    options.iterations > 0 && options.iterations <= 100 &&
                    options.connection_expansions > 0 &&
                    options.connection_expansions <= 1'000'000,
                "Invalid global routing options");
        GlobalPlanner planner(c->value, options);
        // With a RAIL_* option the guides-only plan prices power nets as the realized plan does
        // (trunk classes from PLAN_POWER_WIDTHS), so its plan_cost can rank placements.
        // Without one it is unchanged and ignores PLAN_POWER_WIDTHS, as before.
        planner.read_rail_options();
        if (planner.rail)
          read_width_options(planner);
        // This plans every net against the board without copper: existing copper is treated as
        // replaceable. The router still tests each planned segment and via against the copper
        // that is actually there before laying it.
        auto audit_started = Clock::now();
        require(placement_valid(c->value),
                "Global planning requires a native-legal placement");
        planner.state->placement_audit_s = planner.since(audit_started);
        planner.init(directory);
        planner.access();
        planner.topology();
        planner.negotiate();
        planner.guides();
        c->value.global_plan = planner.state;
        response = global_report(*planner.state);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
// The same negotiation with a wider search window per connection; its connection paths are
// published as exact allocations. The guided evaluation lays those first, after testing each
// exactly, and searches only for what was refused or left unplanned. Guides are still produced
// for that search. evict_mode: paths may cross existing copper, and the plan is report-only.
static const char *plan_realize_impl(pcbdc_candidate *c, pcbdc_global_options options,
                                     const char *directory, bool evict_mode) {
  return guard(
      [&]() -> const char * {
        require(c, "Null candidate");
        require((options.grid_nm == 50'000 || options.grid_nm == 100'000 || options.grid_nm == 200'000) &&
                    std::isfinite(options.seconds) && options.seconds > 0 &&
                    options.seconds <= 3600 && options.expansion_budget > 0 &&
                    options.expansion_budget <= 100'000'000 &&
                    options.iterations > 0 && options.iterations <= 100 &&
                    options.connection_expansions > 0 &&
                    options.connection_expansions <= 1'000'000,
                "Invalid global routing options");
        GlobalPlanner planner(c->value, options);
        planner.emit_allocations = true;
        planner.window_nm = 20'000'000;
        planner.plateau_limit = 20;
        planner.direction_bias = layout_profile().direction_bias;
        planner.via_cost_scale = layout_profile().via_cost_scale;
        {
          const auto &prof = layout_profile();
          planner.quiet_top = uint32_t(std::llround(prof.factor(prof.w_quiet_top) * 100));
          if (planner.quiet_top) {
            const auto d = c->value.db->design;
            planner.long_net.assign(d->nets()->size(), 0);
            std::vector<std::array<int64_t, 4>> box(d->nets()->size(), {INT64_MAX, INT64_MAX, INT64_MIN, INT64_MIN});
            for (uint32_t p = 0; p < d->pads()->size(); ++p) {
              const auto n = d->pads()->Get(p)->net();
              if (n < 0)
                continue;
              const auto at = c->value.pad(p);
              auto &b = box[uint32_t(n)];
              b[0] = std::min(b[0], at.x), b[1] = std::min(b[1], at.y), b[2] = std::max(b[2], at.x), b[3] = std::max(b[3], at.y);
            }
            for (uint32_t n = 0; n < d->nets()->size(); ++n)
              if (box[n][2] >= box[n][0] && std::max(box[n][2] - box[n][0], box[n][3] - box[n][1]) >= prof.quiet_top_length_nm)
                planner.long_net[n] = 1;
          }
        }
        if (const char *bias = pcbdc::option("LAYER_DIRECTION_BIAS"))
          planner.direction_bias = uint32_t(std::clamp(std::atoi(bias), 0, 400));
        read_width_options(planner);
        planner.read_rail_options();
        planner.incremental = routing_current(c->value);
        planner.copper_resources = planner.incremental;
        planner.evictable_resources = evict_mode;
        // The plan was made around the existing copper, so the guided evaluation must
        // continue from that copper and not start from nothing.
        if (planner.incremental)
          planner.state->retained_seed = c->value.digest();
        auto audit_started = Clock::now();
        require(placement_valid(c->value),
                "Global planning requires a native-legal placement");
        planner.state->placement_audit_s = planner.since(audit_started);
        planner.init(directory);
        planner.access();
        planner.topology();
        planner.negotiate();
        planner.guides();
        planner.publish_allocations();
        if (evict_mode) {
          // This plan crosses existing copper: it only reports what to rip and is never laid.
          planner.state->allocations.clear();
          planner.state->retained_seed.clear();
        }
        c->value.global_plan = planner.state;
        response = global_report(*planner.state);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_global_plan_realize(pcbdc_candidate *c, pcbdc_global_options options, const char *directory) {
  return plan_realize_impl(c, options, directory, false);
}
const char *pcbdc_global_plan_evict(pcbdc_candidate *c, pcbdc_global_options options, const char *directory) {
  return plan_realize_impl(c, options, directory, true);
}
const char *pcbdc_global_guides(const pcbdc_candidate *c) {
  return guard(
      [&]() -> const char * {
        require(c && c->value.global_plan, "No global plan");
        const auto &s = *c->value.global_plan;
        require(s.pose_digest == c->value.pose_digest(),
                "Global plan invalidated by placement change");
        require(s.coordinated_report.empty() || !s.coordinated_data.empty(),
                "Plan has summary diagnostics only; rerun with final or full diagnostics for geometry");
        std::ostringstream out;
        out << "{\"major\":1,\"report\":" << global_report(s)
            << ",\"guides\":[";
        bool first = true;
        for (auto g : s.guides) {
          if (!first)
            out << ',';
          first = false;
          out << "{\"net\":" << g.net << ",\"layer\":" << g.layer
              << ",\"x1\":" << g.x1 << ",\"y1\":" << g.y1 << ",\"x2\":" << g.x2
              << ",\"y2\":" << g.y2 << ",\"via\":" << (g.via ? "true" : "false")
              << ",\"conflict\":" << (g.conflict ? "true" : "false") << '}';
        }
        out << "],\"plane_taps\":[";
        first = true;
        for (auto t : s.taps) {
          if (!first)
            out << ',';
          first = false;
          out << "{\"net\":" << t.net << ",\"pad\":" << t.pad
              << ",\"plane\":" << t.plane << ",\"x\":" << t.x
              << ",\"y\":" << t.y
              << ",\"direct\":" << (t.direct ? "true" : "false")
              << ",\"planned\":" << (t.planned ? "true" : "false") << '}';
        }
        out << "],\"connections\":[";
        first = true;
        for (uint32_t n = 0; n < s.nets.size() && s.coordinated_report.empty();
             ++n) {
          const auto &net = s.nets[n];
          for (size_t i = 0; i < net.topology.size(); ++i) {
            auto [a, b] = net.topology[i];
            auto outcome = net.outcomes[i];
            if (!first)
              out << ',';
            first = false;
            const char *reasons[] = {"untested",
                                     "planned",
                                     "grid-access-deficit",
                                     "connection-expansion-limit",
                                     "search-window-exhausted",
                                     "evaluation-budget-interrupted"};
            out << "{\"net\":" << n << ",\"a\":" << net.terminal_pads[a]
                << ",\"b\":" << net.terminal_pads[b]
                << ",\"plane_tap\":" << (net.plane ? "true" : "false")
                << ",\"outcome\":\"" << reasons[outcome.outcome]
                << "\",\"expansions\":" << outcome.expansions << '}';
          }
        }
        out << ']';
        if (!s.coordinated_data.empty())
          out << ",\"coordination\":" << s.coordinated_data;
        out << '}';
        response = out.str();
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
}
